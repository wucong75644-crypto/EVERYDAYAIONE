"""Opt-in ordinary-chat presentation; never a new route, permission or ledger."""
import copy
from dataclasses import dataclass

from services.tools.argument_validation import _issues


def for_entry(runtime, request, prepared):
    """Opt in before routing; a route still cannot grant server-plan authority."""
    from .content_tools import enabled
    context = getattr(prepared, 'execution_context', None)
    skills = getattr(runtime, 'skill_runtime', None)
    selection = getattr(request, 'selected_skill', None)
    if (getattr(selection, 'skill_id', None) == 'ecommerce-main-images'
            or getattr(skills, 'manual_skill_id', None) == 'ecommerce-main-images'
            or 'ecommerce-main-images' in (getattr(skills, 'session_skill_ids', ()) or ())):
        return None
    if (runtime is not None and context is not None and enabled(runtime, context)
            and (getattr(request, 'params', None) or {}).get('_is_smart_mode') is True):
        return ChatContract()
    return None


def resolve_scope(runtime, request, prepared, *, task_review=False):
    from . import content_tools
    from services.task_execution.request_window import input_revision
    from services.task_execution.request_resolution import binding

    context = getattr(prepared, 'execution_context', None)
    if (task_review or runtime is None or request is None or context is None
            or not content_tools.enabled(runtime, context)):
        return None
    workflow = getattr(prepared, 'ecom_workflow', None)
    value = getattr(workflow, 'value', None)
    # A negative "not server selected" test also admits unbound ecommerce.
    # Only an existing, current ordinary-image decision opts in.
    if value is None or getattr(value, 'kind', None) != 'ordinary_image':
        return None
    revision = input_revision(runtime, request)
    selected = binding(runtime) or {}
    if getattr(value, 'input_revision', None) != revision or selected.get('input_revision') != revision:
        return None
    return ChatContract()


@dataclass(frozen=True)
class ChatContract:
    """Ephemeral compiler policy, deliberately absent from checkpoints and wire JSON."""

    def examples(self, examples, parameters):
        for example in examples:
            if _issues(example, parameters, image_hints=False):
                raise ValueError('MODEL_TOOL_EXAMPLE_CONTRACT_MISMATCH')
        return examples

    def route_schema(self, parameters):
        # Require coverage only for ordinary image execution; other routes keep
        # their original contract. Unknown is valid and grants no authority.
        image = {'required': ['kind', 'intent'], 'properties': {
            'kind': {'const': 'ordinary_image'},
            'intent': {'enum': ['generate', 'edit', 'execute_saved', 'repeat', 'write_then_submit_images']}}}
        parameters.setdefault('allOf', []).append({'anyOf': [
            {'not': image}, {'required': ['request_context'], 'properties': {
                'request_context': {'required': ['image_completion_scope']}}}]})

    def reference_guidance(self, guide):
        return guide.replace('看旧图填写{"show_image":{"image_ref":"当前目录编号"}}。',
            '找回旧图按当前阶段的next_step查询、view_image核图和选择；'
            '只有当前tools提供show_image时才能填写show_image，否则选定后由后台展示。')

    def finalize(self, function):
        from services.task_execution.model_tool_contract import _node
        parameters = function.get('parameters', {})
        examples = parameters.get('examples', [])
        self.examples(examples, parameters)
        if function.get('name') == 'resolve_request_target':
            from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
            frame = ImageRequestContext.model_json_schema()
            parameters['properties']['request_context']['properties']['image_completion_scope'] = frame['properties']['image_completion_scope']
            function['description'] += (' 当前请求结束语义可用request_context.image_completion_scope纠正；'
                'terminal表示图片发布即最后交付，continue表示发布后继续工作，无法证明用unknown。'
                'evidence引用当前用户原话；不增加执行批准。')
        if function.get('name') == 'save_task_text':
            fields = parameters.get('properties', {})
            required_form = ('updates' if 'updates' in fields and 'document' not in fields else
                             'document' if 'document' in fields and 'updates' not in fields else None)
            if not examples or required_form and not any(required_form in e for e in examples):
                raise ValueError('MODEL_TOOL_EXAMPLE_CONTRACT_MISSING')
            # Describe the final public fields directly, without relying on
            # replacement of a particular sentence in a native description.
            if 'updates' in fields:
                fields['updates']['description'] = ('仅列选定的修改条目；每项以item_index定位，'
                    '修改字段与item_index并列，省略字段保留已读取原稿，不使用item包装。')
            document = _node(parameters, fields.get('document', {}))
            item = _node(parameters, document.get('properties', {}).get('items', {}).get('items', {}))
            update = _node(parameters, fields.get('updates', {}).get('items', {}))
            for node in (item, update):
                props = node.get('properties', {})
                if 'title' in props:
                    props['title']['description'] = ('条目标题，字段名为title；新建必填，修订未改变则省略。')
                if 'body' in props:
                    props['body']['description'] = '完整正文，保留全部细节和限制，不用摘要或承诺代替。'
                if 'materials' in props:
                    props['materials']['description'] = ('各条实际选定的素材；每项填写reference、role、usage。'
                        '图片reference使用当前image_ref对象；不换素材时修订省略此字段。')
        return function

    def receipt(self, value):
        """Keep format facts; operations are described by the current offered tool."""
        if isinstance(value, list):
            return [self.receipt(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = copy.deepcopy(value)
        contract = result.get('format_contract')
        if isinstance(contract, dict):
            contract.pop('model_input_guidance', None)
        if result.get('code') == 'CONTENT_PRESENTATION_INCOMPLETE' and not result.get('parameters'):
            result['message'] = ('稿件章节未通过校验。按本次tools中的实际字段和issues修正；'
                '保留原目标、完整原文、素材和规格，不改成其他操作。')
        for key, item in result.items():
            if key not in {'body', 'prompt', 'presentation', 'text', 'options', 'display_prefix'}:
                result[key] = self.receipt(item)
        return result

    def repair(self, result, offered):
        """Use precisely the published tool, not a recompiled wider form."""
        from services.task_execution.content_update_wire import public_error
        result = public_error(copy.deepcopy(result))
        if offered is None:
            result.update(recovery={'action': 'retain_draft'},
                          message='当前操作合同不可用，原稿保留；尚未确认执行，不自动更换目标或重试。')
            result.pop('parameters', None)
            return result
        result['parameters'] = copy.deepcopy(offered['parameters'])
        result['message'] = (offered['description']
            + ' 仅修正issues所列错误，保留原操作、目标、全部正文、素材及规格；不增加执行批准。')
        return result
