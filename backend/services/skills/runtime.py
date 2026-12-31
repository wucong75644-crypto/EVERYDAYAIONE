"""Turn-owned Skill control state. Never dispatches business tools or grants IO."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import asdict
import json
from services.tools.argument_validation import decode_tool_arguments
from typing import Any, Literal

from pydantic import Field, ValidationError, field_serializer, model_serializer

from services.skills.contracts import Contract, Sha256, SkillError, SkillKey, RevisionKey
from services.skills.renderer import (
    MAX_ACTIVE_SKILLS, MAX_ARGS_BYTES, MAX_ARGUMENTS, MAX_DIRECTORY_BYTES,
    MAX_DIRECTORY_ENTRIES, MAX_BODY_BYTES, MAX_RENDERED_BYTES, MAX_TURN_RENDERED_BYTES,
    SkillTemplateArgsError, argument_summary, bounded, digest, encoded,
    asset_manifest_digest, prepare_resources, referenced_assets, render_resources, deferred_assets,
)
from services.skills.resolver import SkillCandidate, skill_tool_ceiling
from services.skills.context import instruction_message, model_messages
from services.skills.observability import measure_skill
from services.skills.discovery_policy import retired_platform_skill
from services.skills.selection import SkillSelection
from services.skills.coordination import (
    ActionContext, Composition, CompositionConflict, Participant, build_composition, method_for,
)
from services.skills.workflow_contracts import (
    contract_for, required_protocol_tools, incompatible_protocol_tools, image_planning_participants,
)


from services.skills.resource_runtime import (READ_SKILL_ASSET, READ_SKILL_ASSET_SCHEMA,
    read_skill_asset, validate_resource_snapshot)


ACTIVATE_SKILL = "activate_skill"
ACTIVATE_SKILL_SCHEMA = {
    "type": "function",
    "function": {
        "name": ACTIVATE_SKILL,
        "description": (
            "显式激活本 Turn 的 Skill。skill_id 使用目录中的稳定 ID；模板值由服务端提供。同名时按介绍和适用范围核对稳定ID，不能用名称代替，无法区分先询问。"
            "仅在本轮执行该方法时使用。编写 Skill 时不因方法主题相似而激活。不能创建、升级或移除会话固定绑定。冲突时核对conflicting_skills，只能退出不再适用且可退出的自动方法，不能覆盖固定选择。"
            "此调用是批次屏障，请在下一轮请求业务工具。"
        ),
        "parameters": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "skill_id": {"type": "string"},
            },
            "required": ["skill_id"],
        },
    },
}


DEACTIVATE_SKILL = "deactivate_skill"
SKILL_CONTROL_TOOLS = frozenset({ACTIVATE_SKILL, DEACTIVATE_SKILL, READ_SKILL_ASSET})
DEACTIVATE_SKILL_SCHEMA = {"type": "function", "function": {
    "name": DEACTIVATE_SKILL,
    "description": "退出本轮模型自动选择但不适用的 Skill。不能退出用户手动选择、会话固定或计划任务方法。批次屏障：下一轮按实际工具继续。",
    "parameters": {"type": "object", "additionalProperties": False,
        "properties": {"skill_id": {"type": "string"}}, "required": ["skill_id"]},
}}


class SkillReplayError(RuntimeError):
    """A replay must stop; callers must not fall back to a fresh/latest skill."""


class SkillBindingError(RuntimeError):
    """A mandatory session method cannot be skipped, including on discovery failure."""


class ArgumentSummary(Contract):
    sha256: Sha256
    keys: tuple[str, ...] = Field(max_length=MAX_ARGUMENTS)
    bytes: int = Field(ge=0, le=MAX_ARGS_BYTES)


class ActiveSkill(Contract):
    skill_key: SkillKey
    revision: RevisionKey
    body_sha256: Sha256
    rendered: str
    rendered_sha256: Sha256
    args_summary: ArgumentSummary
    effective_allowed_tool_names: frozenset[str]
    asset_manifest_sha256: Sha256 | None = None
    loaded_asset_ids: tuple[SkillKey, ...] = Field(default=(), max_length=16)
    deferred_asset_ids: tuple[SkillKey, ...] = Field(default=(), max_length=16)

    @model_serializer(mode='wrap')
    def preserve_legacy_resource_snapshot(self, handler):
        result = handler(self)
        if not self.deferred_asset_ids:
            result.pop('deferred_asset_ids', None)
        return result

    @field_serializer("effective_allowed_tool_names", when_used="json")
    def serialize_effective_allowed_tool_names(self, value: frozenset[str]) -> list[str]:
        return sorted(value)


def _manual_dependencies(directory, root, supplied=()):
    """Collect only declared prerequisites, never replace a fixed method."""
    known = set(supplied) | {root}
    pending = [root]
    for key in pending:
        candidate = directory.get(key)
        if candidate is None or (key != root and not candidate.catalog_metadata.model_selectable):
            continue
        for required in getattr(candidate.catalog_metadata.coordination, 'requires', ()):
            if required not in known:
                known.add(required)
                pending.append(required)
    return pending[1:]


def _exclusive_planner_conflict(participants, planners, directory):
    # The historical server planner owns publication. It cannot coauthor
    # an inline draft, while compatible inline writers may share the phase.
    writers = planners | {p.skill_key for p in participants if not p.phase_resident
                          and directory[p.skill_key].catalog_metadata.task_stage is not None}
    if len(writers) > 1 and any(
            c.method == 'ecommerce.server_plan' for p in participants if p.skill_key in planners
            for c in p.contract.claims):
        return writers
    return set()


def _required_activation_order(directory, keys, *, available=()):
    """Resolve fixed methods in binding order, after their prerequisites."""
    ready_keys = set(available)
    waiting = list(keys)
    ordered = []
    while waiting:
        ready = next((key for key in waiting if ready_keys.issuperset(
            getattr(directory[key].catalog_metadata.coordination, 'requires', ()))), None)
        if ready is None:
            return None
        ordered.append(ready)
        ready_keys.add(ready)
        waiting.remove(ready)
    return tuple(ordered)


class RuntimeCheckpoint(Contract):
    version: int = Field(default=1, ge=1, le=2)
    turn_id: str
    directory: tuple[SkillCandidate, ...] = Field(max_length=MAX_DIRECTORY_ENTRIES)
    active: tuple[ActiveSkill, ...] = Field(max_length=MAX_ACTIVE_SKILLS)
    resident: tuple[ActiveSkill, ...] = Field(default=(), max_length=4)
    effective_allowed_tool_names: frozenset[str]
    manual_skill_id: SkillKey | None = None
    session_skill_ids: tuple[SkillKey, ...] = Field(default=(), max_length=MAX_ACTIVE_SKILLS)
    host_allowed_tool_names: frozenset[str] | None = None
    managed_capabilities: dict[str, str] = Field(default_factory=dict)
    context_version: Literal[1, 2] = 1
    scheduled_snapshot: dict | None = None
    composition: Composition | None = None

    @field_serializer("effective_allowed_tool_names", "host_allowed_tool_names", when_used="json")
    def serialize_effective_allowed_tool_names(self, value):
        return sorted(value) if value is not None else None


def control_result(code: str, *, ok: bool = False, **details) -> dict:
    return {"ok": ok, "code": code, **details}


class SkillRuntime:
    def _tool_ceiling(self, *args, **kwargs):
        return skill_tool_ceiling(*args, registry=self.capability_registry, **kwargs)

    def __init__(self, *, turn_id: str, source, platform_tool_names, authorized_tool_names,
                 cancellation_event: asyncio.Event, template_context: dict | None = None,
                 execution_mode: str = "interactive", available_tool_names=None, capability_registry=None, maximum_body=MAX_BODY_BYTES,
                 maximum_rendered=MAX_RENDERED_BYTES, maximum_turn_rendered=MAX_TURN_RENDERED_BYTES, task_execution_state=None, allow_deferred_assets=True):
        if min(maximum_body, maximum_rendered, maximum_turn_rendered) <= 0:
            raise ValueError("Skill byte budgets must be positive")
        self.maximum_body = maximum_body
        self.maximum_rendered = maximum_rendered
        self.maximum_turn_rendered = maximum_turn_rendered
        self.turn_id, self.source = turn_id, source
        self.execution_mode = execution_mode
        self.allow_deferred_assets = allow_deferred_assets and execution_mode == 'interactive'
        self.scheduled_snapshot = None
        self.capability_registry = capability_registry
        self.platform_tool_names = frozenset(platform_tool_names)
        self.available_tool_names = (self.platform_tool_names if available_tool_names is None else
                                     self.platform_tool_names & frozenset(available_tool_names))
        # None is ToolContext's existing unrestricted ceiling, not missing identity.
        self._initial_ceiling = (self.platform_tool_names if authorized_tool_names is None
                                 else self.platform_tool_names & frozenset(authorized_tool_names))
        self._initial_ceiling &= self.available_tool_names
        self.effective_allowed_tool_names = self._initial_ceiling
        self.cancellation_event = cancellation_event
        self.directory: dict[str, SkillCandidate] = {}
        self.active: dict[str, ActiveSkill] = {}
        self.resident: dict[str, ActiveSkill] = {}
        self.task_execution_state = task_execution_state
        self.manual_skill_id: str | None = None
        self.manual_selection: SkillSelection | None = None
        self.session_skill_ids: tuple[str, ...] = ()
        self.template_context = dict(template_context or {})
        self.context_version = 2
        self.recommendation_batch = None
        self.checkpoint_version = 2
        self.action_context = ActionContext()
        self.composition = build_composition(turn_id=turn_id, action=self.action_context,
                                             participants=[], tools=self.effective_allowed_tool_names)

    def _participants(self, active=None):
        result = []
        for key, item in {**self.resident, **(self.active if active is None else active)}.items():
            candidate = self.directory[key]
            sources = []
            if key == self.manual_skill_id:
                sources.append('user')
            if key in self.session_skill_ids:
                sources.append('session')
            if self.scheduled_snapshot is not None:
                sources.append('scheduled')
            result.append(Participant(package_id=str(candidate.package_id), skill_key=key,
                revision=item.revision, body_sha256=item.body_sha256, sources=tuple(sources or ['model']),
                contract=contract_for(candidate, item.body_sha256) if self.checkpoint_version == 2 else None,
                phase_resident=key in self.resident))
        return result

    def _compose(self, active=None, tools=None, action=None):
        return build_composition(turn_id=self.turn_id, action=action or self.action_context,
            participants=self._participants(active), tools=self.effective_allowed_tool_names if tools is None else tools,
            previous=self.composition)

    def set_action(self, action: ActionContext):
        composition = self._compose(action=action)
        if self.allows_dynamic_activation and action.action == 'plan':
            planners = image_planning_participants(composition.participants)
            if conflict := _exclusive_planner_conflict(composition.participants, planners, self.directory):
                raise CompositionConflict(conflict)
        if not required_protocol_tools(composition) <= self.effective_allowed_tool_names:
            raise SkillError('SKILL_REQUIRED_CAPABILITY_UNAVAILABLE')
        self.action_context, self.composition = action, composition

    def prepare_tool_action(self, calls, *, proposal=None):
        actions = set()
        for call in calls:
            if call['name'] == 'plan_ecommerce_images':
                actions.add('plan')
            elif call['name'] == 'generate_image':
                try:
                    args = decode_tool_arguments(call.get('arguments') or '{}', proposal=proposal, call=call)
                except (ValueError, TypeError, RecursionError):
                    continue  # The existing argument-correction boundary owns malformed input.
                if isinstance(args, dict):
                    actions.add('execute_ready' if args.get('plan_source') else 'execute_prompt')
        if len(actions) > 1:
            raise SkillError('SKILL_ACTION_BATCH_CONFLICT')
        if actions:
            action = ActionContext(action=actions.pop(), source='host', plan_id=self.action_context.plan_id)
            if incompatible_protocol_tools(self._compose(action=action)) & {call['name'] for call in calls}:
                raise SkillError('SKILL_TOOL_PROTOCOL_CONFLICT')
            self.set_action(action)

    def filter_protocol_tools(self, tools):
        if self.checkpoint_version != 2:
            return tools
        # A planning tool implies a future plan action even when the current
        # turn is still chat/bootstrap. Do not switch the runtime action merely
        # to disclose schemas, or make unrelated chat resolve future conflicts.
        try:
            composition = self._compose(action=ActionContext(
                action='plan', source='host', plan_id=self.action_context.plan_id))
        except CompositionConflict:
            return tools  # The existing action barrier owns conflicting calls.
        blocked = incompatible_protocol_tools(composition)
        return [tool for tool in tools if tool['function']['name'] not in blocked]

    def narrow_host_tools(self, host_ceiling):
        host = self._initial_ceiling & frozenset(host_ceiling)
        ceiling = self.effective_allowed_tool_names & host
        # A host restriction survives even when the remaining method can no
        # longer run. Exiting that method must not restore revoked authority.
        self._initial_ceiling = host
        if ceiling != self.effective_allowed_tool_names:
            self.composition = self._compose(tools=ceiling)
            self.effective_allowed_tool_names = ceiling

    def restrict_tools(self, host_ceiling):
        self.narrow_host_tools(host_ceiling)
        ceiling = self.effective_allowed_tool_names
        for key in self.active:
            metadata = self.directory[key].catalog_metadata
            if metadata.required_capabilities:
                self._tool_ceiling(metadata, self.platform_tool_names, ceiling,
                                   available_tool_names=self.available_tool_names)
        if not required_protocol_tools(self.composition) <= ceiling:
            raise SkillError('SKILL_REQUIRED_CAPABILITY_UNAVAILABLE')

    def bind_workflow(self, projection):
        if self.checkpoint_version == 2:
            self.composition = build_composition(turn_id=self.turn_id, action=self.action_context,
                participants=self._participants(), tools=self.effective_allowed_tool_names,
                previous=self.composition, workflow_links={'ecommerce': copy.deepcopy(projection)} if projection else {})

    def workflow_method(self, scope):
        return method_for(self.composition, scope)

    def staged(self):
        staged = copy.copy(self)
        staged.active = dict(self.active)
        staged.resident = dict(self.resident)
        staged.recommendation_batch = None
        return staged

    def ordered_control_calls(self, calls, *, proposal=None):
        """Order adjacent activations by dependencies; preserve other barriers."""
        ordered, available = [], set(self.active) | set(self.resident)
        pending = []

        def control_key(call):
            return decode_tool_arguments(call.get('arguments') or '{}', proposal=proposal, call=call).get('skill_id')

        def flush():
            while pending:
                def ready(call):
                    try:
                        key = control_key(call)
                        candidate = self.directory.get(key)
                        contract = getattr(getattr(candidate, 'catalog_metadata', None), 'coordination', None)
                        return contract is None or set(contract.requires) <= available
                    except (ValueError, TypeError, AttributeError, RecursionError):
                        return True
                index = next((i for i, call in enumerate(pending) if ready(call)), 0)
                call = pending.pop(index)
                ordered.append(call)
                try:
                    available.add(control_key(call))
                except (ValueError, TypeError, AttributeError, RecursionError):
                    pass

        for call in calls:
            if call['name'] == ACTIVATE_SKILL:
                pending.append(call)
                continue
            flush()
            ordered.append(call)
            if call['name'] == DEACTIVATE_SKILL:
                try:
                    available.discard(control_key(call))
                except (ValueError, TypeError, AttributeError, RecursionError):
                    pass
        flush()
        return ordered

    def adopt(self, staged):
        if not staged._initial_ceiling <= self._initial_ceiling:
            staged.restrict_tools(self._initial_ceiling)
        self._initial_ceiling &= staged._initial_ceiling
        self.active = staged.active
        self.resident = staged.resident
        self.task_execution_state = staged.task_execution_state
        self.effective_allowed_tool_names = staged.effective_allowed_tool_names
        self.composition = staged.composition
        self.action_context = staged.action_context

    async def activate_required(self, *, completed_phase_ids=()):
        """Validate the complete locked set without exposing partial activation."""
        if self.manual_selection is not None:
            selected = self.directory.get(self.manual_selection.skill_id)
            if selected is None:
                return control_result('SKILL_NOT_AVAILABLE')
            if selected.revision != self.manual_selection.revision:
                return control_result('SKILL_SESSION_REVISION_LOCKED' if selected.skill_key in self.session_skill_ids
                                      else 'SKILL_SELECTION_CHANGED')
        staged = self.staged()
        keys = list(self.session_skill_ids)
        if self.manual_skill_id and self.manual_skill_id not in keys:
            keys.append(self.manual_skill_id)
        if self.scheduled_snapshot is not None:
            keys = list(self.directory)
        completed = set(completed_phase_ids)
        waiting = [key for key in keys if key not in completed and key not in self.resident]
        dependencies = []
        if (self.manual_skill_id in waiting and self.manual_skill_id not in self.session_skill_ids
                and self.allows_dynamic_activation):
            # A hand-picked method can use this turn's authorized candidates.
            # Do not expand session pins, a scheduled snapshot or a finished phase.
            candidates = {c.skill_key for c in self.activation_candidates()} | self.active.keys()
            dependencies = _manual_dependencies(self.directory, self.manual_skill_id, (*keys, *self.resident))
            if any(key in completed or key not in candidates for key in dependencies):
                return control_result('SKILL_DEPENDENCY_UNAVAILABLE', state_unchanged=True,
                                      dependency_status='not_selectable')
            if dependencies and _required_activation_order(
                self.directory, self.session_skill_ids, available=self.resident,
            ) is None:
                # A removed session pin must never come back at a newer revision
                # as a side effect of another selection in the same turn.
                return control_result('SKILL_DEPENDENCY_UNAVAILABLE', state_unchanged=True)
            waiting.extend(dependencies)
            if dependencies and len(set(waiting) | self.active.keys()) > MAX_ACTIVE_SKILLS:
                return control_result('SKILL_TURN_BUDGET_EXCEEDED', state_unchanged=True, dependency_failed=True)
        ordered = _required_activation_order(self.directory, waiting,
                                             available=self.active.keys() | self.resident.keys())
        if ordered is None:
            return control_result('SKILL_DEPENDENCY_UNAVAILABLE', state_unchanged=True,
                                  dependency_status='cycle' if dependencies else None)
        for key in ordered:
            result = await staged.activate(encoded({'skill_id': key}),
                manual=key == self.manual_skill_id, session=key in self.session_skill_ids,
                scheduled=self.scheduled_snapshot is not None)
            if not result['ok']:
                if key in dependencies:
                    return {**result, 'dependency_failed': True, 'state_unchanged': True}
                return result
        staged.composition = staged._compose()
        if self.allows_dynamic_activation and self.action_context.action == 'plan':
            planners = image_planning_participants(staged.composition.participants)
            if conflict := _exclusive_planner_conflict(staged.composition.participants, planners, staged.directory):
                return control_result('SKILL_WORKFLOW_CONFLICT', conflicting_skills=sorted(conflict), state_unchanged=True)
        self.adopt(staged)
        return control_result('SKILL_REQUIRED_SET_ACTIVATED', ok=True,
                              dependency_ids=[key for key in ordered if key in dependencies])

    @property
    def has_deferred_assets(self):
        return self.allow_deferred_assets and any(a.deferred_asset_ids for a in self.active.values())

    @measure_skill('assets')
    async def read_asset(self, arguments):
        result = await read_skill_asset(self, arguments)
        if not result['ok']:
            result['instruction'] = ('核对当前已激活方法和该版本声明的skill_id、asset_id。'
                                     '资源失效、变更或无权访问时停止引用，不能猜测路径或沿用旧版本。')
        return result

    def _check_cancelled(self):
        if self.cancellation_event.is_set():
            raise asyncio.CancelledError

    @property
    def has_active_skills(self):
        return bool(self.active or self.resident)

    def _directory_text(self, candidates) -> str:
        return "[Turn Skill catalog]\n" + encoded([
            {"skill_id": c.skill_key, "name": c.catalog_metadata.name or c.skill_key,
             "revision": c.revision, "description": c.description,
             "triggers": c.catalog_metadata.triggers}
            for c in candidates
        ])

    def _retired(self, key):
        candidate = self.directory.get(key)
        return candidate is not None and retired_platform_skill(key, candidate.scope_kind)

    def model_candidates(self):
        return [c for c in self.directory.values()
                if c.catalog_metadata.model_selectable and not self._retired(c.skill_key)
                and c.skill_key != getattr(self, "selection_completed_method", None)]

    def activation_candidates(self):
        """One candidate set for the model catalog, tool schema and new activation."""
        if not self.allows_dynamic_activation:
            return []
        excluded = set(self.active) | self._finished_methods()
        return [c for c in self.model_candidates() if c.skill_key not in excluded]

    def _finished_methods(self):
        from services.task_execution.methods import completed_phase_bindings
        completed = ({b.skill_key for b in completed_phase_bindings(self.task_execution_state)}
                     if self.task_execution_state is not None else set())
        return set(self.resident) | completed

    async def _active_status(self, candidate):
        previous = self.active.get(candidate.skill_key)
        if previous:
            await self.source.verify_active(candidate, previous)
            self._check_cancelled()
            if candidate.catalog_metadata.required_capabilities:
                self._tool_ceiling(candidate.catalog_metadata, self.platform_tool_names,
                                   self.effective_allowed_tool_names, available_tool_names=self.available_tool_names)
            return control_result("SKILL_ALREADY_ACTIVE", ok=True, skill_id=candidate.skill_key,
                                  revision=previous.revision)

    @staticmethod
    def _activation_request(raw_arguments, *, proposal=None, call=None):
        if not isinstance(raw_arguments, str):
            raise SkillError("SKILL_ACTIVATION_INVALID")
        bounded(raw_arguments, MAX_ARGS_BYTES + 256, "SKILL_ARGS_BUDGET_EXCEEDED")
        request = decode_tool_arguments(raw_arguments, proposal=proposal, call=call)
        if (not isinstance(request, dict) or set(request) - {"skill_id", "args"}
                or not isinstance(request.get("skill_id"), str)):
            raise SkillError("SKILL_ACTIVATION_INVALID")
        return request

    async def rejected_activation_status(self, raw_arguments, *, proposal=None, call=None):
        # Only read existing state. Do not activate or record recommendation feedback.
        if not self.allows_dynamic_activation:
            return None
        try:
            request = self._activation_request(raw_arguments, proposal=proposal, call=call)
            key = request['skill_id']
            if 'args' in request or key not in self.active or self._retired(key) or key in self._finished_methods():
                return None
            return await self._active_status(self.directory[key])
        except Exception:
            # A failed revision check must preserve the original rejection.
            return None

    def activation_schema(self):
        candidates = self.activation_candidates()
        if not candidates:
            return None
        schema = copy.deepcopy(ACTIVATE_SKILL_SCHEMA)
        schema['function']['parameters']['properties']['skill_id']['enum'] = sorted(c.skill_key for c in candidates)
        schema['function']['description'] += '仅用于当前候选中尚未加载的方法；active_skills 中的方法已加载，直接使用。'
        visible = {c.skill_key for c in candidates}
        prerequisites = {
            c.skill_key: [key for key in c.catalog_metadata.coordination.requires if key in visible]
            for c in candidates if c.catalog_metadata.coordination and c.catalog_metadata.coordination.requires
        }
        required = {key: deps for key, deps in prerequisites.items() if deps}
        if required:
            schema['function']['description'] += '选择以下方法时先激活对应依赖，可在同批分别调用：' + encoded(required)
        return schema

    @measure_skill("initialize")
    async def initialize(self, checkpoint: dict | None = None, selection: SkillSelection | None = None,
                         *, load_session_bindings: bool = True, discover_catalog: bool = True):
        self._check_cancelled()
        if checkpoint is not None:
            await self._restore(checkpoint)
            return
        try:
            bindings = await self.source.session_bindings() if load_session_bindings else []
        except Exception:
            raise SkillBindingError("无法加载会话固定的 Skill，请检查会话设置后重试。") from None
        self._check_cancelled()
        bindings = [c for c in bindings if not retired_platform_skill(c.skill_key, c.scope_kind)]
        if len(bindings) > MAX_ACTIVE_SKILLS or len({c.skill_key for c in bindings}) != len(bindings):
            raise SkillBindingError("会话固定的 Skill 超过容量或配置无效，请检查会话设置。")
        self.session_skill_ids = tuple(c.skill_key for c in bindings)
        try:
            if discover_catalog:
                candidates = await self.source.discover()
            elif selection:
                candidates = await self.source.discover_selection(selection)
            else:
                candidates = []
        except Exception:
            if bindings:
                raise SkillBindingError("无法加载会话固定的 Skill，请检查会话设置后重试。") from None
            raise
        self._check_cancelled()
        self.manual_skill_id = selection.skill_id if selection else None
        self.manual_selection = selection
        # Reserve bounded directory capacity for the selection and its prerequisites.
        if self.manual_skill_id and self.manual_skill_id not in self.session_skill_ids:
            dependencies = set(_manual_dependencies(
                {c.skill_key: c for c in candidates}, self.manual_skill_id, self.session_skill_ids))
            candidates = sorted(candidates, key=lambda c: (
                c.skill_key != self.manual_skill_id, c.skill_key not in dependencies))
        selected = list(bindings)
        if (len(self._directory_text(selected).encode("utf-8")) > MAX_DIRECTORY_BYTES
                or len(encoded([c.model_dump(mode="json") for c in selected]).encode("utf-8")) > 65_536):
            raise SkillBindingError("会话固定的 Skill 超过容量，请减少绑定后重试。")
        for candidate in candidates:
            if retired_platform_skill(candidate.skill_key, candidate.scope_kind):
                continue
            if candidate.skill_key in self.session_skill_ids:
                continue
            if not candidate.catalog_metadata.model_selectable and candidate.skill_key != self.manual_skill_id:
                continue
            proposed = selected + [candidate]
            if (len(proposed) > MAX_DIRECTORY_ENTRIES
                    or len(self._directory_text(proposed).encode("utf-8")) > MAX_DIRECTORY_BYTES
                    or len(encoded([c.model_dump(mode="json") for c in proposed]).encode("utf-8")) > 65_536):
                continue
            selected = proposed
        self.directory = {c.skill_key: c for c in selected}

    async def initialize_scheduled(self, snapshot, checkpoint=None):
        from services.skills.scheduled import ScheduledSkillSnapshot, snapshot_ceiling
        parsed = ScheduledSkillSnapshot.parse(snapshot)
        self.scheduled_snapshot = parsed.model_dump(mode="json")
        self._initial_ceiling = snapshot_ceiling(snapshot, self._initial_ceiling, registry=self.capability_registry)
        self.effective_allowed_tool_names = self._initial_ceiling
        if checkpoint is not None:
            await self._restore(checkpoint)
        else:
            self.directory = {p.candidate.skill_key: p.candidate for p in parsed.skills}
            required = await self.activate_required()
            if not required['ok']:
                raise SkillReplayError(required['code'])

    @property
    def allows_dynamic_activation(self):
        return self.execution_mode == "interactive"

    def messages(self) -> list[dict[str, str]]:
        messages = []
        advertised = self.activation_candidates()
        if advertised:
            messages.append({"role": "system", "content": self._directory_text(advertised)})
        for active in self.active.values():
            if self._retired(active.skill_key):
                continue
            messages.append(instruction_message(
                active, self.directory[active.skill_key],
                manual=active.skill_key == self.manual_skill_id, context_version=self.context_version,
                session=active.skill_key in self.session_skill_ids,
                scheduled=self.scheduled_snapshot is not None,
            ))
        if self.composition and any(p.contract and not self._retired(p.skill_key)
                                    for p in self.composition.participants):
            messages.append({'role': 'system', 'content': '[Current Skill composition]\n' + encoded({
                'action': self.action_context.action, 'stage': self.action_context.stage,
                'owners': {scope: key for scope, key in self.composition.owners.items() if not self._retired(key)},
                'instruction': '只执行当前动作适用的方法段。已加载或会话固定不等于必须重跑完整流程；解释问题不启动制作。',
            })})
        return messages

    def ensure_messages(self, messages: list[dict[str, Any]]):
        has_retired = any(self._retired(key) for key in self.directory)
        if self.context_version == 2 or self.checkpoint_version == 2 or has_retired:
            current = self.messages()
            prefixes = ('[Turn Skill instructions:', '[Current Skill composition]', '[Turn Skill catalog]')
            messages[:] = [m for m in messages if not (
                m.get('role') == 'system' and isinstance(m.get('content'), str)
                and m['content'].startswith(prefixes) and m not in current)]
        # Compression may remove earlier system messages; restore exact bounded text.
        missing = [message for message in self.messages() if message not in messages]
        if self.context_version == 1:
            messages.extend(missing)
        else:
            # Keep task instructions in the leading system context. Never split
            # an assistant/tool-result pair or mutate the user's original text.
            boundary = next((i for i, message in enumerate(messages)
                             if message.get('role') != 'system'), len(messages))
            messages[boundary:boundary] = missing

    def _managed_versions(self):
        if self.capability_registry is None:
            return {}
        from services.tools.mcp_grants import ManagedWrite
        from services.tools.mcp_spec import managed_binding

        pins = {}
        for spec in self.capability_registry.specs():
            binding = managed_binding(spec)
            if binding is None or spec.name not in self._initial_ceiling:
                continue
            # Read pins retain their existing format. A write also depends on the
            # paired status contract and installation revision, beyond its schema.
            pins[spec.name] = (digest(encoded(asdict(binding))) if isinstance(binding, ManagedWrite)
                               else spec.capability)
        return pins

    def checkpoint(self) -> dict:
        pins = self._managed_versions()
        return RuntimeCheckpoint(
            managed_capabilities=pins,
            version=self.checkpoint_version,
            turn_id=self.turn_id, directory=tuple(self.directory.values()),
            active=tuple(self.active.values()), resident=tuple(self.resident.values()),
            effective_allowed_tool_names=self.effective_allowed_tool_names,
            manual_skill_id=self.manual_skill_id,
            session_skill_ids=self.session_skill_ids,
            context_version=self.context_version, scheduled_snapshot=self.scheduled_snapshot,
            host_allowed_tool_names=self._initial_ceiling,
            composition=self._compose() if self.checkpoint_version == 2 else None,
        ).model_dump(mode="json", exclude=(
            ({'manual_skill_id'} if self.manual_skill_id is None else set())
            | ({'managed_capabilities'} if not pins else set())
            | ({'resident'} if not self.resident else set())
            | ({'context_version'} if self.context_version == 1 else set())
            | ({'session_skill_ids'} if not self.session_skill_ids else set())
            | ({'scheduled_snapshot'} if self.scheduled_snapshot is None else set())
            | ({'composition'} if self.checkpoint_version == 1 else set())
        ))

    def model_messages(self, messages, tools):
        # Project only the final tool schema's candidates; never retain a stale catalog.
        schema = next((t['function'] for t in tools if t['function']['name'] == ACTIVATE_SKILL), None)
        allowed = (set(schema['parameters']['properties']['skill_id'].get('enum',
                       [c.skill_key for c in self.activation_candidates()])) if schema else set())
        advertised = [c for c in self.activation_candidates() if c.skill_key in allowed]
        had_catalog = any(m.get('role') == 'system' and isinstance(m.get('content'), str)
                          and m['content'].startswith('[Turn Skill catalog]') for m in messages)
        if had_catalog:
            messages = [m for m in messages if not (m.get('role') == 'system'
                        and isinstance(m.get('content'), str) and m['content'].startswith('[Turn Skill catalog]'))]
        if advertised and (self.context_version != 1 or had_catalog):
            messages = list(messages)
            boundary = next((i for i, m in enumerate(messages) if m.get('role') != 'system'), len(messages))
            messages.insert(boundary, {'role': 'system', 'content': self._directory_text(advertised)})
        from services.agent.observability.chat_lifecycle import chat_phase
        visible = [a for a in self.active.values() if not self._retired(a.skill_key)]
        chat_phase('skill.context', turn_id=self.turn_id, metrics={
            'active_count': len(visible), 'tool_count': len(tools),
            'asset_count': sum(len(a.loaded_asset_ids) for a in visible),
            'rendered_bytes': sum(len(a.rendered.encode('utf-8')) for a in visible),
        })
        if self.recommendation_batch is not None and self.allows_dynamic_activation:
            suggestions = [{"skill_id": c.skill_id, "revision": c.revision,
                            "reasons": [r.model_dump(mode="json") for r in c.reasons]}
                           for c in self.recommendation_batch.candidates
                           if c.skill_id in {candidate.skill_key for candidate in advertised}
                           and self.directory[c.skill_id].revision == c.revision]
            if suggestions:
                messages = list(messages)
                boundary = next((i for i, m in enumerate(messages) if m.get("role") != "system"), len(messages))
                messages.insert(boundary, {"role": "system", "content": (
                    "[Skill suggestions — metadata only]\n这些是可忽略的候选，不代表已加载或获得工具权限。"
                    "需要使用时仍须调用 activate_skill；不合适时继续普通流程。\n" + encoded(suggestions))})
        # Rebuild from current filtered schemas; do not persist stale capabilities.
        if self.context_version == 1:
            if any(tool['function']['name'] == 'save_task_text' for tool in tools):
                from services.task_execution.content_block_contract import GUIDANCE
                return [*messages, {'role': 'system', 'content': '[当前平台成果交付规则] ' + GUIDANCE}]
            return messages
        visible_active = [a for a in self.active.values() if not self._retired(a.skill_key)]
        if not visible_active and not self.resident:
            names = [tool['function']['name'] for tool in tools]
            if not self.allows_dynamic_activation or ACTIVATE_SKILL not in names or not advertised:
                return messages
            catalog = self._directory_text(advertised)
            authoring = ('创建或保存 Skill 时，按 prepare_skill_draft 的要求准备候选。'
                         '候选描述的是以后要执行的方法，不能据此激活目录中的业务方法。'
                         if 'prepare_skill_draft' in names else '')
            # The leading catalog can be overshadowed by history on "confirm".
            # Project current facts next to this request; never inherit a binding.
            content = ('[Current Skill selection]\n'
                       + encoded({'active_skills': [], 'available_tools': names})
                       + '\n当前轮尚未激活 Skill。历史“已启用”不是当前轮的激活状态。'
                       + authoring + '按平台 Skill 规则判断当前请求是否仍需要某方法。需要时先从下面当前目录选择该方法并调用 activate_skill。'
                       '只有加载成功后才按正文推进。确需该方法才能确定参数时也先加载，再查看当轮工具定义。\n' + catalog)
            view = [message for message in messages
                    if message != {'role': 'system', 'content': catalog}]
            boundary = next((i for i in range(len(view) - 1, -1, -1)
                             if view[i].get('role') == 'user'), len(view))
            return [*view[:boundary], {'role': 'system', 'content': content}, *view[boundary:]]
        return model_messages(messages, tools, [
            {'skill_id': a.skill_key, 'revision': a.revision,
             'selection': ('scheduled' if self.scheduled_snapshot is not None else 'session' if a.skill_key in self.session_skill_ids
                           else 'user' if a.skill_key == self.manual_skill_id else 'model')}
            for a in visible_active
        ], [instruction_message(
            a, self.directory[a.skill_key], manual=a.skill_key == self.manual_skill_id,
            context_version=self.context_version,
            session=a.skill_key in self.session_skill_ids, scheduled=self.scheduled_snapshot is not None,
        ) for a in visible_active], pending_assets=any(
            set(a.deferred_asset_ids).difference(a.loaded_asset_ids) for a in visible_active))

    def _check_deactivation(self, key):
        if (not self.allows_dynamic_activation or key == self.manual_skill_id
                or key in self.session_skill_ids or self.scheduled_snapshot is not None):
            raise SkillError("SKILL_BINDING_LOCKED")
        if key not in self.active:
            raise SkillError("SKILL_NOT_ACTIVE")
        from services.skills.coordination import owners_for
        remaining = [p for p in self.composition.participants if p.skill_key != key]
        owners_for(remaining, self.action_context)

    def deactivation_blocker(self, key):
        """Project runtime locks without loading a body or changing state."""
        try:
            self._check_deactivation(key)
        except SkillError as error:
            return str(error)
        return None

    async def deactivate(self, raw_arguments: str, *, proposal=None, call=None) -> dict:
        self._check_cancelled()
        try:
            if not isinstance(raw_arguments, str):
                return control_result("SKILL_ACTIVATION_INVALID")
            bounded(raw_arguments, MAX_ARGS_BYTES, "SKILL_ARGS_BUDGET_EXCEEDED")
            request = decode_tool_arguments(raw_arguments, proposal=proposal, call=call)
            if not isinstance(request, dict) or set(request) != {"skill_id"} or not isinstance(request["skill_id"], str):
                return control_result("SKILL_ACTIVATION_INVALID")
            key = request["skill_id"]
            self._check_deactivation(key)
            remaining = {k: a for k, a in self.active.items() if k != key}
            ceiling = self._initial_ceiling
            updated = {}
            for k, active in remaining.items():
                declared = self._tool_ceiling(self.directory[k].catalog_metadata, self.platform_tool_names,
                    self._initial_ceiling, available_tool_names=self.available_tool_names)
                updated[k] = active.model_copy(update={"effective_allowed_tool_names": declared})
                ceiling &= declared
            composition = self._compose(active=updated, tools=ceiling)
            if not required_protocol_tools(composition) <= ceiling:
                raise SkillError('SKILL_REQUIRED_CAPABILITY_UNAVAILABLE')
            self.active = updated
            self.effective_allowed_tool_names = ceiling
            self.composition = composition
            return control_result("SKILL_DEACTIVATED", ok=True, skill_id=key)
        except CompositionConflict as error:
            return control_result(str(error), conflicting_skills=list(error.keys), state_unchanged=True)
        except SkillError as error:
            return control_result(str(error))
        except (ValueError, TypeError, RecursionError):
            return control_result("SKILL_ACTIVATION_INVALID")

    async def activate_manual(self, selection: SkillSelection) -> dict:
        candidate = self.directory.get(selection.skill_id)
        if candidate is None:
            return control_result("SKILL_NOT_AVAILABLE")
        if candidate.revision != selection.revision:
            if candidate.skill_key in self.session_skill_ids:
                return control_result("SKILL_SESSION_REVISION_LOCKED")
            return control_result("SKILL_SELECTION_CHANGED")
        return await self.activate(encoded({"skill_id": selection.skill_id}), manual=True)

    async def activate_session(self, skill_id: str) -> dict:
        if skill_id not in self.session_skill_ids:
            raise SkillBindingError("会话 Skill 配置无效，请检查会话设置。")
        return await self.activate(encoded({"skill_id": skill_id}), session=True)

    @measure_skill("activate")
    async def activate(self, raw_arguments: str, *, manual: bool = False, session: bool = False,
                       scheduled: bool = False, action: ActionContext | None = None,
                       proposal=None, call=None) -> dict:
        result = await self._activate(raw_arguments, manual=manual, session=session, scheduled=scheduled, action=action,
                                      proposal=proposal, call=call)
        if (self.recommendation_batch is not None and not (manual or session or scheduled)
                and isinstance(raw_arguments, str) and len(raw_arguments) <= MAX_ARGS_BYTES + 256):
            try:
                request = decode_tool_arguments(raw_arguments, proposal=proposal, call=call)
                key = request.get("skill_id") if isinstance(request, dict) else None
                candidate = self.directory.get(key) if isinstance(key, str) else None
            except (ValueError, TypeError, RecursionError):
                candidate = None
            if candidate is not None:
                from services.skills.recommendation_service import model_feedback
                await model_feedback(self, candidate, result["ok"])
        return result

    def _check_explicit_scope(self, candidate):
        """Reject incompatible requirements before opening a new method's body."""
        metadata = candidate.catalog_metadata
        peers = [self.directory[key].catalog_metadata for key in self.active]
        if metadata.tool_scope is None and not any(peer.tool_scope is not None for peer in peers):
            return
        ceiling = self._tool_ceiling(metadata, self.platform_tool_names, self.effective_allowed_tool_names,
                                     available_tool_names=self.available_tool_names)
        if ceiling != self.effective_allowed_tool_names:
            for peer in peers:
                if peer.required_capabilities:
                    self._tool_ceiling(peer, self.platform_tool_names, ceiling,
                                       available_tool_names=self.available_tool_names)

    async def _activate(self, raw_arguments: str, *, manual: bool = False, session: bool = False,
                        scheduled: bool = False, action: ActionContext | None = None,
                        proposal=None, call=None) -> dict:
        self._check_cancelled()
        action = action or self.action_context
        if not self.allows_dynamic_activation and not (scheduled and self.scheduled_snapshot is not None):
            return control_result("SKILL_SCHEDULED_ACTIVATION_FORBIDDEN")
        try:
            request = self._activation_request(raw_arguments, proposal=proposal, call=call)
            args = request.get("args", {})
            argument_summary(args)
            if args:
                raise SkillError('SKILL_TEMPLATE_ARGS_SERVER_ONLY')
            candidate = self.directory.get(request["skill_id"])
            if self._retired(request["skill_id"]):
                raise SkillError("SKILL_NOT_AVAILABLE")
            if candidate is None:
                raise SkillError("SKILL_NOT_AVAILABLE")
            if candidate.skill_key in self._finished_methods():
                raise SkillError('TASK_METHOD_PHASE_COMPLETED')
            status = await self._active_status(candidate)
            if status:
                return status
            trusted_selection = (
                manual and candidate.skill_key == self.manual_skill_id
                or session and candidate.skill_key in self.session_skill_ids
                or scheduled and self.scheduled_snapshot is not None)
            if not trusted_selection and candidate.skill_key not in {c.skill_key for c in self.activation_candidates()}:
                raise SkillError("SKILL_NOT_AVAILABLE")
            if len(self.active) >= MAX_ACTIVE_SKILLS:
                raise SkillError("SKILL_TURN_BUDGET_EXCEEDED")
            if self.checkpoint_version == 2 and candidate.catalog_metadata.coordination is not None:
                probe = Participant(package_id=str(candidate.package_id), skill_key=candidate.skill_key,
                    revision=candidate.revision, body_sha256='', sources=('model',),
                    contract=contract_for(candidate, ''))
                from services.skills.coordination import owners_for
                owners_for([*self._participants(), probe], action)
            self._check_explicit_scope(candidate)
            validated = await self.source.load(candidate)
            self._check_cancelled()
            self._validate_identity(candidate, validated)
            remaining = self.maximum_turn_rendered - sum(len(a.rendered.encode('utf-8')) for a in (*self.active.values(), *self.resident.values()))
            maximum = min(self.maximum_rendered, remaining)
            ids, base, values = prepare_resources(validated, self.template_context, maximum,
                maximum_body=self.maximum_body, maximum_rendered=self.maximum_rendered,
                defer_assets=self.allow_deferred_assets and self.checkpoint_version == 2 and self.context_version == 2)
            texts = await self.source.load_assets(candidate, validated, ids) if ids else {}
            self._check_cancelled()
            rendered = render_resources(validated, ids, base, values, texts, maximum)
            summary = ArgumentSummary.model_validate(argument_summary(values))
            bounded(rendered + "".join(a.rendered for a in (*self.active.values(), *self.resident.values())),
                    self.maximum_turn_rendered, "SKILL_TURN_BUDGET_EXCEEDED")
            ceiling = self._tool_ceiling(
                validated.catalog_metadata, self.platform_tool_names, self.effective_allowed_tool_names,
                available_tool_names=self.available_tool_names,
            )
            proposed = dict(self.active)
            proposed[candidate.skill_key] = ActiveSkill(
                skill_key=candidate.skill_key, revision=candidate.revision,
                body_sha256=validated.body_sha256, rendered=rendered,
                rendered_sha256=digest(rendered), args_summary=summary,
                effective_allowed_tool_names=ceiling,
                asset_manifest_sha256=asset_manifest_digest(validated.resources), loaded_asset_ids=ids,
                deferred_asset_ids=(deferred_assets(validated) if self.allow_deferred_assets
                                    and self.checkpoint_version == 2 and self.context_version == 2 else ()),
            )
            if (self.checkpoint_version == 2 and action.action in {'plan', 'other'}
                    and not (manual or session or scheduled)):
                participants = self._participants(proposed)
                planners = image_planning_participants(participants)
                if conflict := _exclusive_planner_conflict(participants, planners, self.directory):
                    raise CompositionConflict(conflict)
                if candidate.skill_key in planners or candidate.catalog_metadata.task_stage is not None:
                    if self.task_execution_state is not None and self.task_execution_state.model_directed:
                        from services.task_execution.direct_loop import saved_image_plans
                        if saved_image_plans(self.task_execution_state):
                            raise SkillError('TASK_METHOD_PHASE_COMPLETED')
            composition = self._compose(active=proposed, tools=ceiling, action=action)
            for key in proposed:
                self._tool_ceiling(self.directory[key].catalog_metadata, self.platform_tool_names, ceiling,
                                   available_tool_names=self.available_tool_names)
            if not required_protocol_tools(composition) <= ceiling:
                raise SkillError('SKILL_REQUIRED_CAPABILITY_UNAVAILABLE')
            self.active = proposed
            self.effective_allowed_tool_names = ceiling
            self.action_context, self.composition = action, composition
            return control_result("SKILL_ACTIVATED", ok=True, skill_id=candidate.skill_key,
                                  revision=candidate.revision,
                                  effective_allowed_tool_names=sorted(ceiling))
        except CompositionConflict as error:
            return control_result(str(error), conflicting_skills=list(error.keys), state_unchanged=True,
                                  recovery_actions=['adjust_selection', 'manage_bindings'])
        except SkillTemplateArgsError as error:
            return control_result(str(error), required_args=error.required_args)
        except SkillError as error:
            return control_result(str(error))
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return control_result("SKILL_ACTIVATION_INVALID")
        except Exception:
            # Storage/DB exception strings may contain paths, SQL or credentials.
            return control_result("SKILL_LOAD_UNAVAILABLE")

    @staticmethod
    def _validate_identity(candidate, validated):
        if (validated.skill_key != candidate.skill_key or validated.revision != candidate.revision
                or validated.catalog_metadata != candidate.catalog_metadata):
            raise SkillError("SKILL_PINNED_METADATA_MISMATCH")
        if digest(validated.body) != validated.body_sha256:
            raise SkillError("SKILL_BODY_HASH_MISMATCH")

    async def _restore(self, raw):
        try:
            checkpoint = RuntimeCheckpoint.model_validate(raw)
            self._initial_ceiling -= {name for name, cap in self._managed_versions().items()
                                      if checkpoint.managed_capabilities.get(name) != cap}
            # Old checkpoints have no recoverable host scope: retain their narrower ceiling.
            self._initial_ceiling &= (checkpoint.host_allowed_tool_names
                if checkpoint.host_allowed_tool_names is not None else checkpoint.effective_allowed_tool_names)
            if self.scheduled_snapshot is None and checkpoint.scheduled_snapshot is not None:
                raise SkillError("SKILL_SCHEDULED_CHECKPOINT_MISMATCH")
            if checkpoint.turn_id != self.turn_id:
                raise SkillError("SKILL_REPLAY_TURN_MISMATCH")
            directory = {c.skill_key: c for c in checkpoint.directory}
            if len(directory) != len(checkpoint.directory) or any(
                not c.catalog_metadata.model_selectable and c.skill_key != checkpoint.manual_skill_id
                and c.skill_key not in checkpoint.session_skill_ids
                and self.scheduled_snapshot is None
                for c in directory.values()
            ):
                raise SkillError("SKILL_REPLAY_DIRECTORY_INVALID")
            if (len(set(checkpoint.session_skill_ids)) != len(checkpoint.session_skill_ids)
                    or not set(checkpoint.session_skill_ids) <= directory.keys()):
                raise SkillError("SKILL_REPLAY_DIRECTORY_INVALID")
            if self.scheduled_snapshot is not None:
                from services.skills.scheduled import ScheduledSkillSnapshot, scheduled_snapshot_matches
                expected = tuple(p.candidate for p in ScheduledSkillSnapshot.parse(self.scheduled_snapshot).skills)
                # v1 has no composition proof. Verify the full activation sequence
                # before loading any method, without repairing gaps on replay.
                if (not scheduled_snapshot_matches(checkpoint.scheduled_snapshot, self.scheduled_snapshot)
                        or checkpoint.directory != expected or checkpoint.manual_skill_id or checkpoint.session_skill_ids
                        or tuple(a.skill_key for a in checkpoint.active) != _required_activation_order(directory, directory)):
                    raise SkillError("SKILL_SCHEDULED_CHECKPOINT_MISMATCH")
            bounded(self._directory_text(directory.values()), MAX_DIRECTORY_BYTES,
                    "SKILL_REPLAY_DIRECTORY_INVALID")
            bounded(encoded([c.model_dump(mode="json") for c in directory.values()]), 65_536,
                    "SKILL_REPLAY_DIRECTORY_INVALID")
            bounded(''.join(a.rendered for a in (*checkpoint.active, *checkpoint.resident)), self.maximum_turn_rendered,
                    'SKILL_REPLAY_RENDER_INVALID')
            if checkpoint.resident:
                if checkpoint.version != 2 or self.execution_mode != 'interactive' or self.task_execution_state is None:
                    raise SkillError('SKILL_PHASE_PROOF_REQUIRED')
                from services.task_execution.methods import completed_phase_bindings
                completed_bindings = {b.skill_key: b for b in completed_phase_bindings(self.task_execution_state)}
            resident_keys = {a.skill_key for a in checkpoint.resident}
            if (len(checkpoint.active) > MAX_ACTIVE_SKILLS
                    or resident_keys & {a.skill_key for a in checkpoint.active}
                    or len(resident_keys) != len(checkpoint.resident)):
                raise SkillError('SKILL_REPLAY_IDENTITY_INVALID')
            active, resident = {}, {}
            ceiling = self._initial_ceiling & checkpoint.effective_allowed_tool_names
            for saved in (*checkpoint.active, *checkpoint.resident):
                bounded(saved.rendered, self.maximum_rendered, 'SKILL_REPLAY_RENDER_INVALID')
                candidate = directory.get(saved.skill_key)
                if candidate is None or saved.skill_key in active or saved.revision != candidate.revision:
                    raise SkillError("SKILL_REPLAY_IDENTITY_INVALID")
                is_resident = saved.skill_key in resident_keys
                metadata = candidate.catalog_metadata
                if not is_resident and metadata.tool_scope is not None and metadata.required_capabilities:
                    self._tool_ceiling(metadata, self.platform_tool_names, ceiling)
                validated = await self.source.load(candidate, restoring=True)
                self._check_cancelled()
                self._validate_identity(candidate, validated)
                bounded(validated.body, self.maximum_body, "SKILL_REPLAY_RENDER_INVALID")
                if saved.body_sha256 != validated.body_sha256:
                    raise SkillError("SKILL_REPLAY_HASH_MISMATCH")
                if saved.asset_manifest_sha256 != asset_manifest_digest(validated.resources):
                    raise SkillError('SKILL_REPLAY_ASSET_MISMATCH')
                validate_resource_snapshot(saved, validated, allow_deferred=self.allow_deferred_assets
                    and checkpoint.version == 2 and checkpoint.context_version == 2)
                if saved.rendered_sha256 != digest(saved.rendered):
                    raise SkillError("SKILL_REPLAY_RENDER_MISMATCH")
                bounded(saved.rendered, self.maximum_rendered, "SKILL_REPLAY_RENDER_INVALID")
                if saved.loaded_asset_ids:
                    if sum(a.bytes for a in validated.resources.assets if a.id in saved.loaded_asset_ids) > self.maximum_rendered:
                        raise SkillError('SKILL_REPLAY_RENDER_INVALID')
                    await self.source.load_assets(candidate, validated, saved.loaded_asset_ids)
                    self._check_cancelled()
                declared_ceiling = None
                if metadata.tool_scope is not None:
                    # Validate the recorded scope against its pinned declaration.
                    # Today's host may have lost optional tools since the save.
                    recorded = saved.effective_allowed_tool_names
                    declared_ceiling = self._tool_ceiling(metadata, recorded, recorded)
                elif metadata.required_capabilities or metadata.allowed_capabilities:
                    declared_ceiling = self._tool_ceiling(
                        metadata, self.platform_tool_names, self.platform_tool_names,
                    )
                elif metadata.tool_policy == 'restricted':
                    declared_ceiling = frozenset(metadata.allowed_tool_names)
                if is_resident:
                    from services.task_execution.methods import profile_for
                    binding = completed_bindings.get(saved.skill_key)
                    if binding is None:
                        from services.task_execution.methods import direct_phase_binding, source_phase_binding
                        binding = (direct_phase_binding(self.task_execution_state, candidate)
                                   or source_phase_binding(self.task_execution_state, candidate, validated))
                    if (binding is None or str(candidate.package_id) != str(binding.package_id)
                            or (saved.revision, saved.body_sha256) != (binding.revision, binding.body_sha256)
                            or profile_for(candidate, validated) != (binding.profile_id, True, binding.contract_source)):
                        raise SkillError('SKILL_PHASE_PROOF_INVALID')
                if (not is_resident and declared_ceiling is not None
                        and not saved.effective_allowed_tool_names <= declared_ceiling):
                    raise SkillError("SKILL_REPLAY_TOOL_SCOPE_INVALID")
                if not is_resident and metadata.tool_scope is None and metadata.required_capabilities:
                    self._tool_ceiling(metadata, self.platform_tool_names, ceiling)
                # Platform policy has no Skill-level tool declaration. Its saved
                # ceiling is narrowed below by the current host authorization.
                if not is_resident and not checkpoint.effective_allowed_tool_names <= saved.effective_allowed_tool_names:
                    raise SkillError("SKILL_REPLAY_TOOL_SCOPE_INVALID")
                # Preserve the saved ceiling even if deployment now offers more tools.
                if is_resident:
                    resident[saved.skill_key] = saved
                else:
                    ceiling &= saved.effective_allowed_tool_names
                    active[saved.skill_key] = saved
            bounded("".join(a.rendered for a in (*active.values(), *resident.values())), self.maximum_turn_rendered,
                    "SKILL_REPLAY_RENDER_INVALID")
            self.directory, self.active, self.resident = directory, active, resident
            self.manual_skill_id = checkpoint.manual_skill_id
            selected = directory.get(checkpoint.manual_skill_id)
            self.manual_selection = (SkillSelection(skill_id=selected.skill_key, revision=selected.revision)
                if selected is not None else None)
            self.session_skill_ids = checkpoint.session_skill_ids
            self.context_version = checkpoint.context_version
            self.effective_allowed_tool_names = ceiling
            self.checkpoint_version = checkpoint.version
            if checkpoint.version == 2:
                saved_composition = checkpoint.composition
                if saved_composition is None or saved_composition.turn_id != self.turn_id:
                    raise SkillError('SKILL_COMPOSITION_INCONSISTENT')
                self.action_context = saved_composition.action_context
                recomputed = self._compose()
                # Revalidate identities/contracts, while preserving the saved
                # revision and the existing permission narrowing on restore.
                if (recomputed.participants != saved_composition.participants
                        or recomputed.owners != saved_composition.owners
                        or not ceiling <= set(saved_composition.effective_allowed_tool_names)):
                    raise SkillError('SKILL_COMPOSITION_INCONSISTENT')
                self.composition = saved_composition.model_copy(update={
                    'effective_allowed_tool_names': tuple(sorted(ceiling))})
            else:
                self.composition = self._compose()
        except SkillError as error:
            raise SkillReplayError(str(error)) from None
        except (ValidationError, ValueError, TypeError):
            raise SkillReplayError("SKILL_REPLAY_CHECKPOINT_INVALID") from None
        except Exception:
            raise SkillReplayError("SKILL_REPLAY_UNAVAILABLE") from None


def skill_budget_options(settings) -> dict:
    """Shared production budgets for interactive and scheduled execution."""
    return {
        "maximum_body": getattr(settings, "skill_max_body_bytes", 262_144),
        "maximum_rendered": getattr(settings, "skill_max_rendered_bytes", 393_216),
        "maximum_turn_rendered": getattr(settings, "skill_max_turn_rendered_bytes", 1_048_576),
    }


async def create_skill_runtime(*, handler, context, runtime, replay_context=None, selection=None, task_mode='smart', recommendations=True, explicit_only=False, intent=None, retry=False):
    """Feature gate precedes repository/storage construction, including old Actors."""
    from core.config import get_settings

    settings = get_settings()
    from services.skills.retry import parse_intent, PinnedIntentSource
    intent = parse_intent(intent) if intent is not None else None
    checkpoint = (replay_context or {}).get("skill_runtime")
    if checkpoint is not None and not isinstance(checkpoint, dict):
        raise SkillReplayError("SKILL_REPLAY_CHECKPOINT_INVALID")
    scheduled = getattr(context, "execution_mode", "interactive") in {"scheduled", "preflight"}
    from services.tools.spec import thaw
    snapshot = ((checkpoint or {}).get("scheduled_snapshot") if checkpoint is not None else
                thaw(context.authorization_snapshot).get("skill_revision_snapshot")) if scheduled else None
    if scheduled and checkpoint and snapshot is None and (checkpoint.get("active") or checkpoint.get("directory")):
        raise SkillReplayError("SKILL_SCHEDULED_CHECKPOINT_MISMATCH")
    enabled = settings.skill_runtime_enabled is True and settings.skill_catalog_enabled is True
    if not enabled or runtime is None:
        if intent is not None and intent.required:
            raise SkillBindingError('原任务的 Skill 当前不可用，无法按原方法重新生成。')
        if (snapshot and snapshot.get("skills")) or (checkpoint and (checkpoint.get("active") or checkpoint.get("session_skill_ids"))):
            raise SkillReplayError("SKILL_REPLAY_RUNTIME_DISABLED")
        return None
    from services.skills.runtime_source import ActorSkillSource
    from services.skills.capability_state import available_tool_names as policy_available_tool_names
    from services.tools.catalog import build_capability_catalog

    source = (ActorSkillSource(handler, context, settings, task_mode=task_mode)
              if task_mode != 'smart' else ActorSkillSource(handler, context, settings))
    if scheduled:
        from dataclasses import replace
        from services.skills.scheduled import ScheduledSkillSource, EMPTY_SNAPSHOT
        snapshot = snapshot if snapshot is not None else dict(EMPTY_SNAPSHOT)
        try:
            source = ScheduledSkillSource(handler, replace(context, execution_mode="scheduled"), settings, snapshot)
        except SkillError as exc:
            raise SkillReplayError(str(exc)) from None
    if intent is not None and not scheduled and checkpoint is None:
        if intent.task_mode != task_mode or intent.selected_skill != selection:
            raise SkillBindingError('原任务 Skill 的模式或版本记录不一致。')
        source = PinnedIntentSource(source, intent, retry=retry)
    workflow_pin = getattr(handler, "_ecom_workflow_pin", None)
    if workflow_pin and not scheduled and checkpoint is None and getattr(source, 'bound_server_planning', False) is True:
        from services.agent.image.ecommerce_planner.workflow import WorkflowSkillSource
        source = WorkflowSkillSource(source, workflow_pin)
    from services.tools.catalog import request_catalog
    live_catalog = await request_catalog(getattr(handler, "db", None), context)
    capability_registry = build_capability_catalog(registry=live_catalog)
    currently_authorized = policy_available_tool_names(capability_registry, context)
    state = SkillRuntime(
        turn_id=runtime.turn_id, source=source, execution_mode=context.execution_mode,
        task_execution_state=getattr(runtime, 'task_execution_state', None),
        allow_deferred_assets=not explicit_only and not scheduled,
        **skill_budget_options(settings),
        capability_registry=capability_registry,
        platform_tool_names=(s.name for s in capability_registry.specs()),
        authorized_tool_names=currently_authorized,
        available_tool_names=currently_authorized,
        cancellation_event=runtime.cancellation_event,
        template_context={
            'actor_user_id': context.actor_user_id, 'org_id': context.org_id,
            'conversation_scope': context.context_scope, 'agent_domain': context.agent_domain,
            'execution_mode': context.execution_mode, 'is_channel': context.context_scope == 'channel',
        },
    )
    # A historical Actor checkpoint without Skill state predates bindings; it
    # must not acquire new session configuration while resuming that old Turn.
    if scheduled:
        try:
            await state.initialize_scheduled(snapshot, checkpoint)
        except SkillError as exc:
            raise SkillReplayError(str(exc)) from None
    else:
        await state.initialize(checkpoint, selection, load_session_bindings=not bool(replay_context),
                               **({"discover_catalog": False} if explicit_only else {}))
    if (recommendations and selection is None and not state.session_skill_ids
            and not scheduled and checkpoint is None and not replay_context
            and getattr(settings, "skill_recommendations_enabled", False) is True):
        from services.skills.recommendation_service import model_recommendations
        await model_recommendations(state)
    runtime.skill_runtime = state
    return state
