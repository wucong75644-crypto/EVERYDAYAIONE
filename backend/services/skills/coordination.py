"""Deterministic composition. Declarations never grant tool or business authority."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import Field, model_validator, model_serializer

from .contracts import Contract, CoordinationContract, SkillAction, SkillError, SkillKey

POLICY_VERSION = 'skill-composition-v1'


class ActionContext(Contract):
    action: SkillAction = 'other'
    stage: str = Field(default='current', max_length=100)
    source: Literal['host', 'workflow', 'checkpoint', 'media', 'scheduled'] = 'host'
    plan_id: str | None = Field(default=None, max_length=64)


class Participant(Contract):
    package_id: str
    skill_key: SkillKey
    revision: str
    body_sha256: str
    sources: tuple[Literal['user', 'session', 'model', 'scheduled'], ...]
    contract: CoordinationContract | None = None
    phase_resident: bool = False

    @model_serializer(mode='wrap')
    def preserve_old_projection(self, handler):
        value = handler(self)
        if not self.phase_resident:
            value.pop('phase_resident', None)
        return value


class Composition(Contract):
    version: Literal[1] = 1
    revision: int = Field(default=0, ge=0)
    policy_version: Literal['skill-composition-v1'] = POLICY_VERSION
    turn_id: str
    action_context: ActionContext = Field(default_factory=ActionContext)
    participants: tuple[Participant, ...] = Field(default=(), max_length=8)
    owners: dict[str, str] = Field(default_factory=dict)
    workflow_links: dict[str, Any] = Field(default_factory=dict)
    effective_allowed_tool_names: tuple[str, ...] = ()

    @model_validator(mode='after')
    def consistent(self):
        if sum(not p.phase_resident for p in self.participants)>4 or sum(p.phase_resident for p in self.participants)>4:
            raise ValueError('SKILL_COMPOSITION_CAPACITY_EXCEEDED')
        expected = owners_for(self.participants, self.action_context)
        if self.owners != expected or len({p.skill_key for p in self.participants}) != len(self.participants):
            raise ValueError('SKILL_COMPOSITION_INCONSISTENT')
        return self


class CompositionConflict(SkillError):
    def __init__(self, keys, code='SKILL_WORKFLOW_CONFLICT'):
        self.keys = tuple(sorted(set(keys)))
        super().__init__(code)


def owners_for(participants, action: ActionContext):
    # Only a unique owner can control an action. Multiple compatible writers
    # provide advice until the model names the method for an individual draft.
    claims = {}
    keys = {p.skill_key for p in participants}
    for p in participants:
        contract = p.contract
        if contract is None:
            continue
        if not set(contract.requires) <= keys:
            raise CompositionConflict([p.skill_key, *contract.requires], 'SKILL_DEPENDENCY_UNAVAILABLE')
        if not p.phase_resident:
            for claim in contract.claims:
                if action.action in claim.actions:
                    claims.setdefault(claim.scope, {})[p.skill_key] = claim.method
    owners = {}
    for scope, writers in claims.items():
        if len(writers) == 1:
            owners[scope], = writers
        elif (action.action != 'plan' or set(writers.values()) - {'image.prompt', 'ecommerce.inline'}
              or any('scheduled' in p.sources for p in participants)):
            raise CompositionConflict(writers)
    return owners


def method_for(composition: Composition | None, scope: str):
    if composition is None:
        return None
    key = composition.owners.get(scope)
    if key is None:
        # Compatible co-authors still constrain the protocol, even when
        # there is no single owner. Never infer an owner from load order.
        methods = {c.method for p in composition.participants if p.contract and not p.phase_resident
                   for c in p.contract.claims if c.scope == scope and composition.action_context.action in c.actions}
        return next(iter(methods)) if len(methods) == 1 else None
    for p in composition.participants:
        if p.skill_key == key and p.contract and not p.phase_resident:
            return next(c.method for c in p.contract.claims
                        if c.scope == scope and composition.action_context.action in c.actions)
    return None


def build_composition(*, turn_id, action, participants, tools, previous=None, workflow_links=None):
    owners = owners_for(participants, action)
    values = dict(turn_id=turn_id, action_context=action, participants=tuple(participants),
                  owners=owners, effective_allowed_tool_names=tuple(sorted(tools)),
                  workflow_links=(workflow_links if workflow_links is not None else
                                  previous.workflow_links if previous else {}))
    candidate = Composition(**values)
    if previous:
        if candidate.model_dump(exclude={'revision'}) == previous.model_dump(exclude={'revision'}):
            return previous
        candidate = candidate.model_copy(update={'revision': previous.revision + 1})
    elif participants or action.action != 'other':
        candidate = candidate.model_copy(update={'revision': 1})
    return candidate


def validate_configuration(participants):
    """A fixed set must support every action it declares."""
    for action in ('plan', 'execute_ready', 'execute_prompt', 'edit', 'explain', 'other'):
        owners_for(participants, ActionContext(action=action))
