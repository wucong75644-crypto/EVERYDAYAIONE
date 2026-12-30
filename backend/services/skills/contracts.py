"""Immutable control-plane contracts; skill content is never executable here."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal, TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_serializer, model_validator

if TYPE_CHECKING:
    from services.skills.assets import SkillResources


def _empty_resources():
    from services.skills.assets import SkillResources
    return SkillResources()


SkillKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
RevisionKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class SkillError(ValueError):
    """Stable, secret-free error code for an internal control-plane caller."""


MAX_ACTIVE_SKILLS = 4
MAX_CHAT_SKILL_DEPENDENCIES = MAX_ACTIVE_SKILLS - 1  # Keep one slot for the workflow itself.
MAX_CHAT_SKILL_BODY_CHARS = 50_000


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


CapabilityKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")]
CatalogText = Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
ConversationScope = Literal["user", "channel"]
AgentDomain = Literal["general", "erp"]
ExecutionMode = Literal["interactive", "scheduled", "preflight"]
SkillFileType = Literal["pdf", "docx", "xlsx", "csv", "pptx", "image", "text"]
SkillTaskMode = Literal['smart', 'image-i2i', 'image-t2i', 'image-ecom', 'video']
SkillAction = Literal['plan', 'execute_ready', 'execute_prompt', 'edit', 'explain', 'other']


class WorkflowClaim(Contract):
    scope: CapabilityKey
    method: CapabilityKey
    actions: tuple[SkillAction, ...] = Field(min_length=1, max_length=6)


class CoordinationContract(Contract):
    version: Literal[1] = 1
    kind: Literal['guidance', 'workflow']
    claims: tuple[WorkflowClaim, ...] = Field(default=(), max_length=16)
    requires: tuple[SkillKey, ...] = Field(default=(), max_length=4)

    @model_validator(mode='after')
    def valid_claims(self):
        if (self.kind == 'guidance' and self.claims) or (self.kind == 'workflow' and not self.claims):
            raise ValueError('SKILL_COORDINATION_INVALID')
        pairs = [(c.scope, action) for c in self.claims for action in c.actions]
        if len(pairs) != len(set(pairs)) or len(self.requires) != len(set(self.requires)):
            raise ValueError('SKILL_COORDINATION_INVALID')
        return self


class SkillCapabilityStatus(Contract):
    capability: CapabilityKey
    required: StrictBool
    available: StrictBool


class TaskStageContract(Contract):
    """Explicit output protocol; it never declares business authority."""
    version: Literal[1] = 1
    output_profile: Literal['reference-prompts-v1', 'content-blocks-v1', 'ecommerce-image-plan-v1']
    restriction_scope: Literal['phase', 'task'] = 'task'


class SkillToolScope(Contract):
    """An explicit ceiling, independent of the capabilities needed to run."""

    mode: Literal['inherit', 'subset', 'none']
    names: tuple[Annotated[str, Field(strict=True, pattern=r'^[a-zA-Z0-9_-]+$', max_length=200)], ...] = ()

    @field_validator('names', mode='before')
    @classmethod
    def explicit_names(cls, value):
        if not isinstance(value, (list, tuple)):
            raise ValueError('SKILL_TOOL_SCOPE_INVALID')
        return value

    @model_validator(mode='after')
    def validate_names(self):
        if self.mode == 'subset':
            if not self.names or len(set(self.names)) != len(self.names):
                raise ValueError('SKILL_TOOL_SCOPE_INVALID')
        elif 'names' in self.model_fields_set:
            raise ValueError('SKILL_TOOL_SCOPE_INVALID')
        return self

    @model_serializer(mode='wrap')
    def serialize_scope(self, handler):
        result = handler(self)
        if self.mode != 'subset':
            result.pop('names', None)
        return result


class SkillCatalogMetadata(Contract):
    """Published frontmatter `catalog`; immutable with its revision.

    Legacy metadata keeps its explicit tool ceiling. New authoring can opt into
    platform tools; this never grants access or overrides ToolPolicy.
    """

    name: CatalogText | None = None
    triggers: tuple[CatalogText, ...] = Field(default=(), max_length=32)
    model_selectable: StrictBool = False
    conversation_scopes: tuple[ConversationScope, ...] = ("user",)
    agent_domains: tuple[AgentDomain, ...] = ("general",)
    execution_modes: tuple[ExecutionMode, ...] = ("interactive",)
    task_modes: tuple[SkillTaskMode, ...] = Field(default=('smart',), min_length=1, max_length=5)
    actor_user_ids: tuple[UUID, ...] = ()
    required_permissions: tuple[CatalogText, ...] = ()
    required_feature_flags: tuple[CatalogText, ...] = ()
    allowed_tool_names: tuple[CatalogText, ...] = ()
    required_capabilities: tuple[CapabilityKey, ...] = Field(default=(), max_length=64)
    allowed_capabilities: tuple[CapabilityKey, ...] = Field(default=(), max_length=64)
    recommended_file_types: tuple[SkillFileType, ...] = Field(default=(), max_length=7)
    tool_policy: Literal['restricted', 'platform'] = 'restricted'
    tool_scope: SkillToolScope | None = None
    coordination: CoordinationContract | None = None
    task_stage: TaskStageContract | None = None
    content_protocol: Literal['content-objects-v2'] | None = None

    @model_validator(mode='after')
    def unambiguous_tool_policy(self):
        if 'tool_scope' in self.model_fields_set:
            if self.tool_scope is None:
                raise ValueError('SKILL_TOOL_SCOPE_INVALID')
            if {'tool_policy', 'allowed_tool_names', 'allowed_capabilities'} & self.model_fields_set:
                raise ValueError('SKILL_TOOL_POLICY_CONFLICT')
            if self.tool_scope.mode == 'none' and self.required_capabilities:
                raise ValueError('SKILL_CAPABILITY_CONFLICT')
        if self.allowed_capabilities and not set(self.required_capabilities) <= set(self.allowed_capabilities):
            raise ValueError('SKILL_CAPABILITY_CONFLICT')
        if self.tool_policy == 'platform' and self.allowed_tool_names:
            raise ValueError('SKILL_TOOL_POLICY_CONFLICT')
        return self

    def require_writable_scope(self):
        # Direct publication lacks the approval checks of the authoring workflow.
        if self.tool_scope is not None:
            raise SkillError('SKILL_TOOL_SCOPE_READ_ONLY')

    @model_serializer(mode='wrap')
    def preserve_legacy_metadata(self, handler):
        result = handler(self)
        if self.tool_scope is None:
            result.pop('tool_scope', None)
        else:
            result.pop('allowed_tool_names', None)
        for key in ('required_capabilities', 'allowed_capabilities'):
            if not getattr(self, key):
                result.pop(key, None)
        # Keep old review hashes and checkpoint metadata byte-compatible.
        if not self.recommended_file_types:
            result.pop('recommended_file_types', None)
        if self.task_modes == ('smart',):
            result.pop('task_modes', None)
        if self.tool_policy == 'restricted':
            result.pop('tool_policy', None)
        if self.coordination is None:
            result.pop('coordination', None)
        if self.content_protocol is None:
            result.pop('content_protocol', None)
        if self.task_stage is None:
            result.pop('task_stage', None)
        return result


class PackageCreate(Contract):
    skill_key: SkillKey
    source: Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
    scope_kind: Literal["platform", "org", "personal"]
    org_id: UUID | None = None
    owner_user_id: UUID | None = None

    @model_validator(mode="after")
    def validate_owner(self):
        if self.scope_kind == "org":
            valid = self.org_id is not None and self.owner_user_id is None
        elif self.scope_kind == "personal":
            valid = self.org_id is None and self.owner_user_id is not None
        else:
            valid = self.org_id is None and self.owner_user_id is None
        if not valid:
            raise ValueError("SKILL_OWNER_INVALID")
        return self


class SkillPackage(PackageCreate):
    id: UUID
    created_at: datetime


class PublishRevision(Contract):
    revision: RevisionKey
    content_sha256: Sha256  # Entire SKILL.md, including frontmatter, as stored.
    body_sha256: Sha256  # Exact UTF-8 bytes after the closing frontmatter line.


class SkillRevision(PublishRevision):
    reviewed: bool = False
    id: UUID
    package_id: UUID
    nas_path: str  # Canonical relative SKILL.md path under SKILL_STORAGE_ROOT.
    summary: str
    catalog_metadata: SkillCatalogMetadata = Field(default_factory=SkillCatalogMetadata)
    status: Literal["published", "deprecated", "disabled", "retired"]
    created_at: datetime


class SkillAssignment(Contract):
    org_id: UUID | None
    package_id: UUID
    revision_id: UUID
    enabled: bool
    priority: int
    updated_at: datetime


class ActivationAuditCreate(Contract):
    package_id: UUID
    revision_id: UUID
    outcome: Literal["activated", "skipped", "failed"]
    reason_code: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_.-]+$")]
    conversation_id: UUID | None = None
    turn_id: UUID | None = None


@dataclass(frozen=True)
class ValidatedSkill:
    nas_path: str
    skill_key: str
    revision: str
    content_sha256: str
    body_sha256: str
    summary: str
    body: str
    catalog_metadata: SkillCatalogMetadata = field(default_factory=SkillCatalogMetadata)
    resources: 'SkillResources' = field(default_factory=_empty_resources)


def revision_path(package: SkillPackage | PackageCreate, revision: str) -> str:
    """Ownership is part of the storage namespace, never a caller-supplied path."""
    owner = ("platform" if package.scope_kind == "platform" else
             f"personal/{package.owner_user_id}" if package.scope_kind == "personal" else
             f"org/{package.org_id}")
    return f"{owner}/{package.skill_key}/{revision}/SKILL.md"
