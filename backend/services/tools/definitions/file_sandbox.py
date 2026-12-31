"""file_sandbox ToolSpec ownership. Business handlers are unchanged."""

from dataclasses import dataclass
import unicodedata

from ..spec import DiscoveryEntry, Exposure, ToolAvailability, ToolPolicyRules, ToolSpec
from . import file_schemas
from . import code_schemas


@dataclass(frozen=True, kw_only=True)
class RestoreSpec(ToolSpec):
    def operation_target(self, arguments):
        # resolve_restore_record always binds a supplied ID, even with a name.
        # Otherwise _find_deleted_record matches exact paths or slash-delimited
        # suffixes. Comparison never replaces record resolution or the write lock.
        if "record_id" in arguments:
            key = arguments["record_id"]
            return {}, f"id:{key}" if type(key) is int and 0 < key < 2**63 else None
        name = arguments.get("filename")
        if set(arguments) != {"filename"} or not isinstance(name, str):
            return {}, None
        name = unicodedata.normalize("NFKC", name.strip()).casefold()
        if (not name.isprintable() or any(c in name for c in "\\:")
                or any(not part or part != part.strip().rstrip(".") for part in name.split("/"))):
            return {}, None
        return {}, "/" + name

    def targets_overlap(self, first, second):
        if not first or not second:
            return True
        if first.startswith("id:") or second.startswith("id:"):
            return first == second or first.startswith("id:") != second.startswith("id:")
        return first.endswith(second) or second.endswith(first)

    def pending_targets_overlap(self, first, second):
        # Different deletion records can still point to the same destination.
        if any(key and key.startswith("id:") for key in (first, second)):
            return True
        return self.targets_overlap(first, second)


def build_specs():
    schemas = {}
    schemas.update((s["function"]["name"], s) for s in file_schemas.build_file_tools())
    schemas.update((s["function"]["name"], s) for s in code_schemas.build_code_tools())
    return (
        ToolSpec(
            discovery=(DiscoveryEntry(
                aliases=('文件搜索', '文件检索', '搜文件'),
                purposes=('按文件名查找', '查找附件', '列目录', '查看文件名', '文件列表'),
            ),),
            name='file_search', capability='workspace.file.search', schema=schemas['file_search'],
            domain='general', availability=ToolAvailability(feature_flags=('file_workspace_enabled',)),
            risk_level='safe', parallelizable=True, cacheable=True,
            effects=('file_index',), executor_type="legacy", handler_key='file_search',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.file_sandbox.build_specs", definition_kind="explicit",
            catalog_order=19, catalog_groups=('file_tools',), core=True, legacy_plan_visible=True,
            compatibility_notes=('interactive search defaults to the authorized workspace; scope=current restricts to current attachments; scope never grants access',),
            legacy_validation_schema=file_schemas.FILE_TOOL_SCHEMAS.get('file_search'),
            policy_rules=ToolPolicyRules(
                operation='read',
                plan_allowed=True,
                execution_modes=('interactive', 'scheduled', 'preflight'),
                action_rule=None,
                required_permissions=(),
            ),
        ),
        ToolSpec(
            discovery=(DiscoveryEntry(aliases=('文件分析', '文件读取', '完整结构')),),
            name='file_analyze', capability='platform.file_analyze', schema=schemas['file_analyze'],
            domain='general', availability=ToolAvailability(feature_flags=('file_workspace_enabled',)),
            risk_level='safe', parallelizable=True, cacheable=True,
            effects=('workspace_artifacts', 'file_index'), executor_type="legacy", handler_key='file_analyze',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.file_sandbox.build_specs", definition_kind="explicit",
            catalog_order=20, catalog_groups=('file_tools',), core=True, legacy_plan_visible=True,
            compatibility_notes=('file_id preferred; legacy path and scope retained',),
            legacy_validation_schema=file_schemas.FILE_TOOL_SCHEMAS.get('file_analyze'),
            policy_rules=ToolPolicyRules(
                operation='analysis',
                plan_allowed=True,
                execution_modes=('interactive', 'scheduled', 'preflight'),
                action_rule=None,
                required_permissions=(),
            ),
        ),
        ToolSpec(
            name='file_delete', capability='workspace.file.delete', schema=schemas['file_delete'],
            domain='general', availability=ToolAvailability(feature_flags=('file_workspace_enabled',)),
            risk_level='dangerous', parallelizable=False, cacheable=False,
            effects=('workspace_delete', 'deletion_record'), executor_type="legacy", handler_key='file_delete',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.file_sandbox.build_specs", definition_kind="explicit",
            catalog_order=21, catalog_groups=('file_tools',), core=True, legacy_plan_visible=True,
            compatibility_notes=('file_ids and legacy files retained; handler accepts string or list', 'when both are given, resolved file_ids are appended to files; do not replace this behavior'),
            legacy_validation_schema=file_schemas.FILE_TOOL_SCHEMAS.get('file_delete'),
            policy_rules=ToolPolicyRules(
                operation='business_write',
                plan_allowed=False,
                execution_modes=('interactive', 'scheduled'),
                action_rule=None,
                required_permissions=(),
            ),
        ),
        RestoreSpec(
            name='restore_file', capability='platform.restore_file', schema=schemas['restore_file'],
            domain='general', availability=ToolAvailability(feature_flags=('file_workspace_enabled',)),
            risk_level='safe', parallelizable=False, cacheable=False,
            effects=('workspace_write', 'deletion_record'), executor_type="legacy", handler_key='restore_file',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.file_sandbox.build_specs", definition_kind="explicit",
            catalog_order=22, catalog_groups=('file_tools',), core=True, legacy_plan_visible=True,
            compatibility_notes=('legacy safe risk and serial scheduling retained despite workspace writes',),
            legacy_validation_schema=file_schemas.FILE_TOOL_SCHEMAS.get('restore_file'),
            policy_rules=ToolPolicyRules(
                operation='business_write',
                plan_allowed=False,
                execution_modes=('interactive', 'scheduled'),
                action_rule=None,
                required_permissions=(),
            ),
        ),
        ToolSpec(
            delivery_kinds=('file',),
            name='code_execute', capability='sandbox.code.execute', schema=schemas['code_execute'],
            domain='shared', availability=ToolAvailability(feature_flags=('sandbox_enabled',)),
            risk_level='confirm', parallelizable=True, cacheable=False,
            effects=('kernel_state', 'workspace_artifacts'), executor_type="legacy", handler_key='code_execute',
            exposure=Exposure.PUBLIC,
            source="services.tools.definitions.file_sandbox.build_specs", definition_kind="explicit",
            catalog_order=23, catalog_groups=('code_tools',), core=True, legacy_plan_visible=True,
            compatibility_notes=('Kernel state and workspace artifacts require fresh execution across calls',),
            legacy_validation_schema=code_schemas.CODE_TOOL_SCHEMAS.get('code_execute'),
            policy_rules=ToolPolicyRules(
                operation='analysis',
                plan_allowed=True,
                execution_modes=('interactive', 'scheduled', 'preflight'),
                action_rule=None,
                required_permissions=(),
            ),
        ),
    )
