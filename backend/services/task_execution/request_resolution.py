"""Bind semantic targets to real requests before restoring or dispatching work.

The model interprets language. This module compares identities and versions;
neither user words nor document titles are routing rules.
"""
from __future__ import annotations

import copy
import json
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictInt, field_validator, model_validator

from .contracts import Fact, TaskError, TaskState
from . import action_target_contract

CONTEXT = '_request_context_v1'
KEY = '_request_resolution_v1'
RESPOND = 'respond_without_execution'
SELECT = 'resolve_request_target'
RESPONSE_SCHEMA = {'type': 'function', 'function': {'name': RESPOND,
    'description': '缺少信息或目标有歧义时，单独提交本轮澄清问题或解释并结束本轮，不执行业务。'
                   '仅填写需要用户回答的问题或事实说明，不声称已受理/生成。此调用会立即结束本轮，不能当进度通知或行动预告。若信息已足够，直接调用对应业务工具。写方案用保存正文工具。',
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['purpose'],
        'properties': {'purpose': {'type': 'string', 'enum': ['clarification', 'explanation', 'finish_delivery']},
            'text': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
            'content_sources': {'type': 'array', 'minItems': 1, 'maxItems': 256, 'uniqueItems': True,
                'items': {'type': 'object', 'title': 'ContentDeliveryReference', 'additionalProperties': False,
                    'required': ['artifact_id', 'revision'], 'properties': {
                        'artifact_id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                        'revision': {'type': 'integer', 'minimum': 1}}}}},
        'oneOf': [
            {'properties': {'purpose': {'enum': ['clarification', 'explanation']}},
             'required': ['text'], 'not': {'required': ['content_sources']}},
            {'properties': {'purpose': {'const': 'finish_delivery'}}, 'required': ['content_sources'],
             'not': {'required': ['text']}}]}}}


def response_schema(runtime=None):
    from .content_delivery import receipt
    schema = copy.deepcopy(RESPONSE_SCHEMA)
    parameters = schema['function']['parameters']
    if runtime is not None:
        delivery = receipt(runtime, None)
        if 'finish_delivery' not in delivery['allowed_actions']:
            parameters['properties']['purpose']['enum'].remove('finish_delivery')
            parameters['properties'].pop('content_sources')
            parameters['oneOf'] = parameters['oneOf'][:1]
        elif context(runtime) is None:
            parameters['properties']['purpose']['enum'] = ['finish_delivery']
            parameters['properties'].pop('text')
            parameters['oneOf'] = parameters['oneOf'][1:]
        if 'finish_delivery' in delivery['allowed_actions']:
            parameters['examples'] = [{'purpose': 'finish_delivery',
                'content_sources': delivery['saved_sources']}]
    schema['function']['description'] += (
        ' 已保存且交付open时，purpose=finish_delivery只填写全部已提交稿件的content_sources及revision，'
        '不填text、不复制正文，不新增保存。它只关闭文字交付，不授权或替代业务执行。')
    return schema


TARGET_BASES = {
    'current': ('current_input',),
    'request': ('active_request', 'explicit_reference'),
    'content': ('active_request', 'explicit_reference'),
    'image': ('current_input', 'active_request', 'explicit_reference'),
    'ambiguous': ('ambiguous',),
}


def scope_target_schema(definition, active):
    if not active:
        for form in [definition, *definition['oneOf']]:
            basis = form['properties']['basis']
            basis['enum'] = [value for value in basis['enum'] if value != 'active_request']


class Target(Fact):
    model_config = {**Fact.model_config, 'json_schema_extra': {'oneOf': [
        {'properties': {'kind': {'const': kind}, 'basis': {'enum': list(TARGET_BASES[kind])}},
         'required': ['kind', 'basis', *required]}
        for kind, required in (
            ('current', ()), ('request', ('source_message_id',)),
            ('content', ('artifact_id', 'revision', 'item_indices')),
            ('image', ('source_message_id', 'content_index')), ('ambiguous', ()))
    ]}}
    kind: Literal['current', 'request', 'content', 'image', 'ambiguous']
    basis: Literal['current_input', 'active_request', 'explicit_reference', 'ambiguous']
    source_message_id: str | None = Field(default=None, description='图片复制target_fields.source_message_id；稿件复制source_request.message_id。不是轮次数或文件ID。')
    artifact_id: str | None = Field(default=None, min_length=1, max_length=200)
    revision: int | None = Field(default=None, strict=True, ge=1)
    item_indices: tuple[StrictInt, ...] = Field(default=(), max_length=100,
        description='只列用户本次实际操作的原条目编号。第三个为[3]；第一和第三个为[1,3]。目录有三项不代表操作全部，未改项后台保留。')
    content_index: int | None = Field(default=None, strict=True, ge=0, description='复制target_fields.content_index，不自行按图片数量计数。')

    @field_validator('source_message_id')
    @classmethod
    def message_identity(cls, value):
        return str(UUID(value)) if value is not None else None

    @model_validator(mode='after')
    def identity(self):
        if self.kind in {'request', 'image'} and self.source_message_id is None:
            raise ValueError('REQUEST_TARGET_MESSAGE_REQUIRED')
        if self.kind == 'content':
            if not self.artifact_id or self.revision is None or not self.item_indices:
                raise ValueError('REQUEST_TARGET_CONTENT_REQUIRED')
        elif self.artifact_id is not None or self.revision is not None or self.item_indices:
            raise ValueError('REQUEST_TARGET_CONTENT_CONFLICT')
        if any(type(i) is not int or not 1 <= i <= 100 for i in self.item_indices) or len(set(self.item_indices)) != len(self.item_indices):
            raise ValueError('REQUEST_TARGET_ITEMS_INVALID')
        if (self.kind == 'image') != (self.content_index is not None):
            raise ValueError('REQUEST_TARGET_IMAGE_CONFLICT')
        if self.basis not in TARGET_BASES[self.kind]:
            raise ValueError('REQUEST_TARGET_BASIS_INVALID')
        return self


def ordinary_chat(runtime):
    projection = getattr(runtime, 'workflow_projection', None) or {}
    return bool(getattr(runtime, 'chat_input_facts', None)
                and not (isinstance(projection, dict) and projection.get('kind') == 'main_images'))


def selection_schema(runtime=None):
    from services.agent.image.ecommerce_planner.workflow import IMAGE_INTENTS, ImageRequestContext
    frame = ImageRequestContext.model_json_schema()
    definitions = frame.pop('$defs', {})
    if runtime is not None and (context(runtime) or {}).get('catalog_version') == 2:
        scope_target_schema(definitions['Target'], active_request(context(runtime)))
        for branch in definitions['Target']['oneOf']:
            if branch['properties']['kind']['const'] == 'content':
                branch['required'].append('source_message_id')
        # This control repairs a target, not unrelated delivery authorization.
        # Unmentioned validated directives remain with the existing workflow.
        for key in ('media', 'deliveries', 'continue_delivery', 'platform_changed', 'platform'):
            frame['properties'].pop(key, None)
    # The control cannot select a null target. Expose the required object
    # directly so a nested validation failure keeps its precise field path.
    frame['properties']['target'] = {'$ref': '#/$defs/Target'}
    frame['required'] = ['target', 'focus']
    from .image_history import selection_purpose
    purpose = selection_purpose(runtime) if runtime is not None else None
    examples = [example for example in action_target_contract.selection_examples() if purpose is None or example['intent'] == purpose[0]]
    guidance = action_target_contract.GUIDANCE if purpose else action_target_contract.SELECTION_GUIDANCE
    return {'type': 'function', 'function': {'name': SELECT,
        'description': '核对最近请求或读取来源后，明确选择/纠正本次动作与目标。只单独调用，不执行业务；'
                       'request_context填写所选需求的规格、素材和target，不沿用无关旧方案。intent=explain时用image_action=analyze表示分析，display_existing表示实际向用户展示已有图；改成其他意图时image_action填null。未准备执行稿、未派发且没有接回旧任务时可纠正。'
                       ' 历史图片的名称和模型填写的role不是视觉事实；requires_view_before_selection=true时必须先核图，再选择该图。重新展示仍引用原图image_ref，不作为新的生成事件。'
                       ' image_plan判断新稿是否用于将来出图；reference_usage与本轮是否出图独立。参考用户产品/风格创作可执行提示词时用input，仅明确只供分析时用analysis。'
                       + guidance + action_target_contract.IMAGE_EXECUTION_GUIDANCE,
        'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['intent', 'request_context'],
                       'allOf': action_target_contract.schema_rules(), 'examples': examples,
                       '$defs': definitions,
                       'properties': {'intent': {'type': 'string', 'enum': list(IMAGE_INTENTS)}, 'request_context': frame,
                           'image_execution': action_target_contract.IMAGE_EXECUTION_SCHEMA}}}}


def selection_contract(parameters, arguments):
    # Each Target alternative requires a different constant kind. For a known
    # kind, its branch gives field-level errors in the original validation.
    frame = arguments.get('request_context')
    target = frame.get('target') if isinstance(frame, dict) else None
    if not isinstance(target, dict):
        return parameters
    definitions = parameters['$defs']
    definition = definitions['Target']
    for branch in definition['oneOf']:
        if branch['properties']['kind']['const'] == target.get('kind'):
            selected = dict(definition)
            selected.pop('oneOf')
            selected['allOf'] = [*selected.get('allOf', ()), branch]
            return {**parameters, '$defs': {**definitions, 'Target': selected}}
    return parameters


def validate_action_target(runtime, target, focus, intent):
    if not isinstance(target, dict):
        return
    action_target_contract.validate(intent, target.get('kind'))
    if ((context(runtime) or {}).get('catalog_version') == 2 and target.get('kind') == 'content'
            and intent in {'execute_saved', 'repeat'} and focus == 'current_request'):
        raise TaskError('REQUEST_TARGET_FOCUS_CONFLICT')


async def select(runtime, request, prepared, args):
    if ordinary_chat(runtime):
        raise TaskError('CHAT_CONTENT_CONTROL_UNAVAILABLE')
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    workflow = getattr(prepared, 'ecom_workflow', None)
    raw_frame = args['request_context']
    # Preserve specific target errors before checking execution authority.
    validate_action_target(runtime, raw_frame.get('target'), raw_frame.get('focus'), args['intent'])
    from .request_window import action as selected_action, input_revision
    revision = input_revision(runtime, request)
    selected = selected_action(runtime, request, revision=revision)
    previous_binding = binding(runtime) or {}
    previous = selected.intent if selected and previous_binding.get('status') == 'resolved' else None
    if previous_binding.get('input_revision') == revision and (
            previous_binding.get('image_execution') == 'not_requested'
            or (previous_binding.get('rejection') or {}).get('image_execution') == 'not_requested'):
        previous = 'write'  # Target repair cannot upgrade a negative decision for the same input.
    draft_only = previous in {'write', 'explain'}
    execution = args.get('image_execution')
    if execution is not None and execution not in action_target_contract.IMAGE_EXECUTION_SCHEMA['enum']:
        raise TaskError('REQUEST_TARGET_IMAGE_EXECUTION_NOT_CONFIRMED')
    intent = action_target_contract.resolve_intent(args['intent'], execution, previous=previous,
        legacy=(context(runtime) or {}).get('catalog_version') != 2)
    if intent is None:
        raise TaskError('REQUEST_TARGET_IMAGE_EXECUTION_NOT_CONFIRMED')
    if (context(runtime) or {}).get('catalog_version') == 2 and workflow and workflow.value:
        previous = workflow.value.request_context
        merged = previous.model_dump(mode='json', exclude_none=True) if previous else {}
        old_target = Target.model_validate(merged['target']).model_dump(exclude={'basis'}) if merged.get('target') else None
        new_target = Target.model_validate(raw_frame['target']).model_dump(exclude={'basis'}) if raw_frame.get('target') else None
        if old_target != new_target:
            for field in ('size', 'size_rules', 'canvas_image', 'canvas_resource', 'materials', 'reference_usage', 'image_plan', 'content_change'):
                merged.pop(field, None)
            # Approval belongs to an exact saved object, never to a corrected
            # image/request. Waiting conditions may survive an alias change
            # within the same request, but cannot cross request ownership.
            def source(target):
                if target and target['kind'] == 'current':
                    return context(runtime)['input_message_id']
                return (target or {}).get('source_message_id')
            media = merged.get('media') or {}
            old_source, new_source = source(old_target), source(new_target)
            if (media.get('artifact_id') or media.get('approved')
                    or old_source and new_source and old_source != new_source):
                merged.pop('media', None)
        raw_frame = {**merged, **raw_frame}
    if intent != args['intent']:
        raw_frame = action_target_contract.without_image_dispatch(raw_frame)
    if intent != 'explain':
        raw_frame = {**raw_frame, 'image_action': None}
    frame = ImageRequestContext.model_validate(raw_frame)
    if frame.target is None or frame.focus is None:
        raise TaskError('REQUEST_TARGET_CONTROL_UNAVAILABLE')
    state = getattr(runtime, 'task_execution_state', None)
    if state is not None:
        if str(state.root_task_id) != str(runtime.task_id) or state.operations:
            raise TaskError('REQUEST_TARGET_EXECUTION_ALREADY_BOUND')
    recovering_display = False
    snapshot = context(runtime)
    if input_only(runtime) and previous_binding.get('input_message_id') == snapshot.get('input_message_id'):
        # Selecting a catalog object cannot supply an execution decision. This
        # path is the same before and after a checkpoint, without workflow IO.
        if (previous_binding.get('input_revision') != revision
                or previous_binding.get('execution_task_id') != str(runtime.task_id)):
            raise TaskError('REQUEST_TARGET_UNRESOLVED')
        current_source(runtime, request, snapshot)
        if execution == 'requested' or intent in action_target_contract.IMAGE_EXECUTION_INTENTS:
            raise TaskError('REQUEST_TARGET_IMAGE_EXECUTION_NOT_CONFIRMED')
        # An exact old image can still use the existing read-only display
        # recovery. Persist its projection without manufacturing an action.
        recovering_display = (workflow is not None and intent == 'explain' and frame.target.kind == 'image'
                              and (previous_binding.get('rejection') or {}).get('code') == 'IMAGE_WORKFLOW_UNAVAILABLE')
        if not recovering_display:
            freeze(runtime, request, frame.target.model_dump(mode='json', exclude_none=True), focus=frame.focus)
            return {'ok': True, 'accepted': False, 'status': 'target_selected',
                    'resolution': model_context(runtime)['resolution']}
    if workflow is None or workflow.value is None or workflow.value.kind != 'ordinary_image':
        raise TaskError('REQUEST_TARGET_CONTROL_UNAVAILABLE')
    old = copy.deepcopy(binding(runtime))
    old_value = workflow.value
    # Correcting a target does not change the authenticated input's quantity.
    # Never borrow an old window's count when resolving a new user request.
    image_count = proposal = None
    try:
        value = freeze_frame(runtime, request, frame, intent)
        from .request_window import same_target
        same_input = old and old.get('input_revision') == revision
        same = same_target(old, value)
        proposal = old.get('proposal') if same_input else None
        executing = intent in action_target_contract.IMAGE_EXECUTION_INTENTS
        if proposal and executing and (not same or intent != proposal['intent'] or execution != 'requested'):
            raise TaskError('REQUEST_TARGET_IMAGE_EXECUTION_NOT_CONFIRMED')
        # Only the frozen, authenticated identity can carry a scoped delivery.
        # Alternate references to the same user message have the same subject.
        prior = (old or {}).get('action') or {}
        if prior:
            previous_deliveries = selected.request_context.get('deliveries', ())
            frame.deliveries = [d for d in previous_deliveries if same or d not in {'document', 'image'}]
            value['action']['request_context']['deliveries'] = list(frame.deliveries)
        if same:
            if executing or intent == 'write' and frame.image_plan:
                image_count = (proposal or prior).get('image_count')
                if image_count is None and old_value.input_revision == revision:
                    image_count = old_value.image_count
            elif set(frame.deliveries) & {'document', 'image'}:
                image_count = prior.get('image_count')
            value['action']['image_count'] = image_count
        if intent == 'other' and (draft_only or execution == 'not_requested' or proposal):
            value['image_execution'] = 'not_requested'
        if recovering_display:
            value.pop('action')
        workflow.value = workflow.value.model_copy(update={'intent': intent, 'request_context': frame,
            'input_revision': value['input_revision'], 'image_count': image_count})
        await workflow.save()
        workflow._coordinated = False
    except BaseException:
        workflow.value = old_value
        if old is None:
            runtime.checkpoint_base.pop(KEY, None)
        else:
            runtime.checkpoint_base[KEY] = old
        raise
    return {'ok': True, 'accepted': False, 'status': 'target_selected',
            'resolution': model_context(runtime)['resolution']}


def context(runtime):
    return (getattr(runtime, 'checkpoint_base', {}) or {}).get(CONTEXT)


def requires_catalog(checkpoint):
    """Only a fresh user window may establish its input catalog."""
    if checkpoint is None:
        return False
    bootstrap = (checkpoint.get('_task_bootstrap') or {}).get('input') or {}
    execution = checkpoint.get('_task_execution') or {}
    return bool(bootstrap.get('model_directed')
                or execution.get('model_directed') or '_task_direct_plan' in checkpoint)


def missing_catalog(checkpoint, *, protocol=None, scope=None):
    if checkpoint is None or checkpoint.get(CONTEXT):
        return False
    # Saved admission survives rollout changes. The enqueue stamp alone
    # cannot enroll a conversation outside the original task scope.
    from .bootstrap import admits_new_task
    return requires_catalog(checkpoint) or (
        protocol == 'model_directed' and scope is not None and admits_new_task(scope))


def receipt_resume(runtime):
    return (getattr(runtime, 'task_image_completion', None) is not None
            or getattr(runtime, 'task_native_event_pending', False))


def lost_input(runtime, request):
    if receipt_resume(runtime):
        return False
    return (bool(getattr(runtime, 'chat_input_facts', None)) and not context(runtime)
            or missing_catalog(getattr(request, 'replay_context', None)))


def binding(runtime):
    # Dedicated workflow and pre-catalog protocol only.
    if ordinary_chat(runtime):
        return None
    return planner_binding(runtime)


def planner_binding(runtime):
    return (getattr(runtime, 'checkpoint_base', {}) or {}).get(KEY)


def groups(runtime):
    from .content_objects import catalog
    from .direct_loop import followup_source
    result = []
    state = getattr(runtime, 'task_execution_state', None)
    source = followup_source(runtime)
    if state is None and source:
        state = TaskState.model_validate(source['state'])
    if state is not None:
        creators = {a.id: str(a.source_task_id) for a in state.artifacts}
        from .content_objects import ContentRecord, objects
        documents = {a.id: ContentRecord.model_validate_json(a.inline_text) for a in objects(state)}
        for group in catalog(state, for_model=True):
            record = documents[group['artifact_id']]
            inputs = [[m.model_dump(mode='json') for m in item.materials if m.usage == 'input']
                      for item in record.document.items]
            result.append({**group, 'root_task_id': str(state.root_task_id),
                           'creation_task_id': creators[group['artifact_id']], 'item_inputs': inputs})
    result.extend(copy.deepcopy(getattr(runtime, 'task_content_groups', ())))
    unique = {}
    for group in result:
        unique.setdefault((group['artifact_id'], group['revision']), group)
    latest = {}
    for group in unique.values():
        key = (group.get('root_task_id'), group.get('object_key') or group['artifact_id'])
        latest[key] = max(latest.get(key, 0), group['revision'])
    return [group for group in unique.values() if group['revision'] == latest[
        (group.get('root_task_id'), group.get('object_key') or group['artifact_id'])]]


def active_request(snapshot):
    """Ordering only selects focus among recorded actions, never parses prose."""
    current = snapshot['input_message_id']
    for row in snapshot['requests']:
        if row['message_id'] == current:
            continue
        previous = row.get('resolution')
        focus = row.get('focus') or (previous or {}).get('focus')
        if focus == 'retain_previous':
            continue
        if focus == 'selected_target' and previous and previous.get('status') == 'resolved':
            if row.get('has_execution_state'):
                return row['message_id']
            return previous['target'].get('source_message_id', row['message_id'])
        # Legacy/unknown focus is visible as a recent-request barrier. It is
        # never silently skipped just because discussion did not create work.
        return row['message_id']
    return None


def native_context(runtime):
    snapshot = context(runtime)
    if snapshot is None:
        return None
    if ordinary_chat(runtime):
        from .request_catalog import project
        from .reference_boundary import NativeContext
        from .image_history import selection_metadata
        requests = [{k: copy.deepcopy(v) for k,v in row.items()
                     if k not in {'source_sha256','resolution','focus','selected_images','intent'}}
                    for row in snapshot['requests']]
        images = [{k: copy.deepcopy(v) for k,v in image.items() if k not in {'source_sha256','root_task_id'}}
                  for image in snapshot.get('image_results', [])]
        if snapshot.get('image_reference_version') == 1:
            selection_metadata(runtime, images, model_view=True)
            for row in requests:
                selection_metadata(runtime, row.get('images', []), model_view=True)
        result = project({**snapshot,'requests':requests,'image_results':images}, groups(runtime), None, planner_fields=False)
        for row in result['recent_requests']:
            row.pop('selected_images', None)
            excerpt = row.get('text_excerpt') or ''
            row['text_requires_read'] = bool(row.get('text_requires_read') or len(excerpt)>200)
            row['text_excerpt'] = excerpt[:200]
        result.update(input_message_id=snapshot['input_message_id'], catalog_version=2, image_results=images,
            instruction='按每次调用的实际来源填写引用。摘要不完整时先读取原文。查看图片不等于展示，缺少资料时向用户询问。')
        if snapshot.get('regenerated_source_tasks'):
            result['instruction'] += ('历史回复曾重新生成。标有 superseded_by_regeneration 的是旧稿，不能按同名或相同序号替代新稿。'
                '按用户指定的来源核对新稿。未保存时读取对应的实际回复，核对并保存所选正文和素材后执行；无法核实时请用户引用具体方案。')
        return NativeContext(result)
    def public_resolution(value):
        if not value:
            return None
        return {'status': value['status'], 'focus': value.get('focus'),
                **({'rejection': copy.deepcopy(value['rejection'])} if value.get('rejection') else {}),
                'target': {key: val for key, val in value['target'].items() if key in Target.model_fields}}
    requests = []
    for row in snapshot['requests']:
        public = {key: copy.deepcopy(val) for key, val in row.items() if key not in {'source_sha256', 'resolution'}}
        public['resolution'] = public_resolution(row.get('resolution'))
        requests.append(public)
    result = {'input_message_id': snapshot['input_message_id'],
            'recent_requests': requests,
            'image_results': [{key: copy.deepcopy(val) for key, val in image.items() if key not in {'source_sha256','root_task_id'}}
                              for image in snapshot.get('image_results', [])],
            'active_request_message_id': active_request(snapshot),
            'resolution': public_resolution(binding(runtime)),
            'instruction': 'recent_requests含尚未提交的真实需求；未提交不是已受理或等待批准。'
                '先核对本次目标，再使用content_source。历史完成项不是当前任务的默认答案。'
                'text_requires_read=true的摘要不含完整要求，准备执行前必须读取原消息。'
                '目标不明确或缺少资料时，提出具体问题，澄清不等于执行业务。'
                '已有完整有效的引用时直接使用。目标纠正与业务执行分开。'
                '目标缺稿时依据真实需求准备新稿，不执行无关旧稿。'}
    if snapshot.get('image_reference_version') == 1:
        from .image_history import selection_metadata
        selection_metadata(runtime, result['image_results'], model_view=True)
        for row in requests:
            selection_metadata(runtime, row.get('images', []), model_view=True)
    if snapshot.get('catalog_version') == 2:
        from .request_catalog import project
        result['image_results'] = [{**image, 'target_fields': {'kind': 'image',
                                   'source_message_id': image['source_message_id'], 'content_index': image['content_index']}}
                                  for image in result['image_results']]
        public_snapshot = {**snapshot, 'requests': requests, 'image_results': result['image_results']}
        projected = project(public_snapshot, groups(runtime), result['resolution'])
        focused = next((r for r in projected['recent_requests'] if r['message_id'] == result['active_request_message_id']), None)
        selected_id = ((result['resolution'] or {}).get('target') or {}).get('source_message_id')
        selected = next((r for r in projected['recent_requests'] if r['message_id'] == selected_id), None)
        index = []
        for row in projected['recent_requests']:
            item = {key: copy.deepcopy(val) for key, val in row.items()
                    if key not in {'new_uploads', 'quoted_images', 'resolution'}}
            item['text_excerpt'] = (row.get('text_excerpt') or '')[:200]
            item['text_requires_read'] = row.get('text_requires_read', False) or len(row.get('text_excerpt') or '') > 200
            index.append(item)
        result.update(catalog_version=2, recent_requests=index,
                      current_turn=projected['current_turn'], focused_request=focused,
                      saved_groups=projected['saved_groups'])
        if selected and selected_id not in {snapshot['input_message_id'], result['active_request_message_id']}:
            result['selected_request'] = selected
        result['instruction'] += ('轮次为真实用户消息的来源编号，不是自动执行规则。new_uploads是当轮新增附件；'
            'quoted_images是客户端携带的历史引用，保留原始来源；selected_images是模型解析的使用关系，不能冒充用户明确指定。'
            'chat_turn_status只表示聊天回合，不表示图片任务完成。没有保存稿的需求仍是有效候选，不用旧稿补缺。'
            '保存稿标题属于历史记录，不解释为当前任务。content目标填写source_message_id，复制其source_request.message_id；'
            '图片目标复制目录中的图片选择字段，纠正和路由使用同一引用。'
            '新上传和历史参考可同时使用，没有上传不代表自动继承最近图片。')
        result['instruction'] += ('用户已经明确的约束应当保留，不自行提出删除/改写等新选项或反复确认；'
            '仅当执行确实缺少必要信息且无法从原话取得时澄清。目标已明确且未改变时无需重复调用目标纠正工具。')
    rejection = (result.get('resolution') or {}).get('rejection') or {}
    candidate = rejection.get('candidate_target') or {}
    if rejection.get('code') == 'REQUEST_TARGET_IMAGE_REQUIRES_VIEW' and candidate.get('kind') == 'image':
        from .image_history import selection_recovery
        rejection['recovery'] = selection_recovery(runtime, {
            'message_id': candidate['source_message_id'], 'content_index': candidate['content_index']},
            intent=rejection.get('requested_intent', 'explain'),
            image_action=rejection.get('image_action', 'display_existing'), model_view=True)
        rejection['instruction'] = '保留原候选和用户动作；核图或选择不等于展示或生成。'
    from .reference_boundary import NativeContext
    return NativeContext(result)


def model_context(runtime):
    """Explicit transport projection; native consumers use native_context."""
    result = native_context(runtime)
    if result is None:
        return None
    from .reference_boundary import for_runtime
    boundary = for_runtime(runtime)
    projected = boundary.context(result)

    return projected


def freeze_frame(runtime, request, frame, intent, *, image_count=None, router=False):
    """One admission contract for router choices and later model corrections."""
    raw = frame.target.model_dump(mode='json', exclude_none=True) if frame.target else None
    validate_action_target(runtime, raw, frame.focus, intent)
    if (context(runtime) or {}).get('catalog_version') == 2 and raw:
        if raw['kind'] == 'content' and intent in {'execute_saved', 'repeat'}:
            selected = next((g for g in groups(runtime) if g['artifact_id'] == raw['artifact_id'] and g['revision'] == raw['revision']), None)
            if (selected
                    and any(item['item_index'] in raw['item_indices']
                            and frame.size_for(item['item_index']).get('mode') == 'inherit_reference'
                            and item.get('options', {}).get('aspect_ratio') == 'auto'
                            for item in selected['items'])):
                # Do not adopt the old task and then discover this known frozen
                # size conflict at native dispatch. Preserve the recipe or
                # author a new version; never silently drop user constraints.
                raise TaskError('REQUEST_TARGET_SAVED_SIZE_CHANGED')
        if (raw['kind'] == 'content' and intent in {'execute_saved', 'repeat'} and frame.materials
                and frame.content_change != 'body'):
            selected = next((g for g in groups(runtime) if g['artifact_id'] == raw['artifact_id'] and g['revision'] == raw['revision']), None)
            if selected is not None and 'item_inputs' in selected:
                inputs = [selected['item_inputs'][i - 1] for i in raw['item_indices'] if i <= len(selected['item_inputs'])]
                allowed = {(m['reference'].get('message_id'), m['reference'].get('content_index'))
                           for item in inputs for m in item}
                if inputs and all(inputs) and any(m.usage == 'input' and (
                        m.reference.message_id, m.reference.content_index) not in allowed for m in frame.materials):
                    raise TaskError('REQUEST_TARGET_SAVED_INPUTS_CHANGED')
    selected = next((g for g in groups(runtime) if raw and raw['kind'] == 'content'
        and g['artifact_id'] == raw['artifact_id'] and g['revision'] == raw['revision']), None)
    if (frame.image_plan and intent in {'write', 'write_then_submit_images'}
            and frame.reference_usage != 'analysis' and frame.materials
            and all(material.usage == 'analysis' for material in frame.materials)):
        # The author must verify an unspecified use against the original input.
        # Keep the candidate identities for registration and ask for per-plan roles.
        frame.materials = None
    from .request_window import normalize_media
    normalize_media(frame, selected)
    result = freeze(runtime, request, raw, focus=frame.focus)
    if result is not None:
        # A request reference binds the user's words, not an image draft.
        # Keep router estimates separate until the model selects the action.
        # Direct generation remains callable under its original policy.
        if (router and raw and raw['kind'] in {'current', 'request'}
                and intent in {'write', 'write_then_submit_images', 'generate'}):
            result['proposal'] = {'intent': intent, 'image_count': image_count}
            # The original route has already verified image_execution.
            # A proposal does not select strict authoring or require registration.
            images_due = 'image' in frame.deliveries and intent in action_target_contract.IMAGE_EXECUTION_INTENTS
            if not images_due:
                frame.deliveries = [kind for kind in frame.deliveries if kind != 'image']
            if not (images_due or frame.image_plan and 'document' in frame.deliveries):
                image_count = None
            if intent == 'write_then_submit_images':
                intent = 'generate' if images_due else ('write' if 'document' in frame.deliveries else 'other')
            if intent != 'generate':
                from .item_confirmation import MediaDirective
                safe = action_target_contract.without_image_dispatch({'media': frame.media.model_dump()})
                frame.media = MediaDirective.model_validate(safe['media'])
            frame.image_plan = None
        description = frame.model_dump(mode='json', exclude_none=True, exclude={'target', 'focus'})
        if raw and raw['kind'] != 'content' and frame.confirmation is not None:
            description['media'] = {**description['media'], 'wait_for': [], 'wait_all': False}
        result['action'] = {'intent': intent, 'image_count': image_count, 'request_context': description}
    return result


def current_source(runtime, request, snapshot):
    """Match the catalog row used by project() to the Actor's input anchor."""
    if not isinstance(snapshot, dict):
        raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')
    message_id = snapshot.get('input_message_id')
    rows = snapshot.get('requests')
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')
    matches = [row for row in rows if row.get('message_id') == message_id]
    if not matches or matches[0].get('task_id') != request.task_id or any(
            row.get('task_id') == request.task_id for row in matches[1:]):
        raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')
    digest = matches[0].get('source_sha256')
    anchor = request.context_anchor
    owner = runtime.task_execution_state or runtime.task_bootstrap
    if (not message_id or message_id != getattr(anchor, 'input_message_id', None)
            or type(snapshot.get('context_revision')) is not int
            or snapshot['context_revision'] != getattr(anchor, 'base_revision', None)
            or str(runtime.conversation_id) != request.conversation_id
            or owner is None or str(owner.actor_user_id) != request.user_id
            or str(owner.conversation_id) != request.conversation_id
            or not isinstance(digest, str) or len(digest) != 64
            or any(c not in '0123456789abcdef' for c in digest)
            or str(runtime.task_id) != request.task_id):
        raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')
    parts = getattr(runtime, 'request_source_parts', None)
    if parts is not None:
        verify_source_parts(matches[0], parts)
    return matches[0]


def verify_source_parts(row, parts):
    """384 hashes JSONB text before schema defaults and URL adaptation."""
    import hashlib
    import json
    from decimal import Decimal

    def pg_text(value):
        if isinstance(value, dict):
            # jsonb orders keys by UTF-8 byte length then binary order.
            keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
            return '{' + ', '.join(pg_text(k) + ': ' + pg_text(value[k]) for k in keys) + '}'
        if isinstance(value, list):
            return '[' + ', '.join(map(pg_text, value)) + ']'
        if isinstance(value, float):
            return format(Decimal(str(value)), 'f')
        return json.dumps(value, ensure_ascii=False, allow_nan=False)

    text_indices = [i for i, part in enumerate(parts) if part.get('type') == 'text']
    strings = [parts[i]['text'] for i in text_indices if parts[i].get('text') is not None]
    text = chr(10).join(strings) if strings else None
    images = []
    for index, part in enumerate(parts):
        if (part.get('type') in ('image','image_url','input_image') or
                part.get('type') == 'file' and (part.get('mime_type') or '').startswith('image/')):
            images.append(dict(name=part.get('name'), reference=dict(message_id=row['message_id'],content_index=index),
                client_reference=dict(message_id=part['source_message_id'],content_index=part.get('source_content_index'))
                    if part.get('source_message_id') is not None else None))
    expected = dict(source_sha256=hashlib.sha256(pg_text(parts).encode()).hexdigest(),
                    text_excerpt=text[:4000] if text is not None else None, text_part_indices=text_indices,
                    text_requires_read=len(text)>4000 if text is not None else None, images=images)
    if any(key not in row or row[key] != value for key,value in expected.items()):
        raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')


def freeze(runtime, request, raw, *, focus=None):
    """Validate a router selection and freeze it to this authenticated input."""
    from .content_delivery import input_revision
    snapshot = context(runtime)
    if snapshot is None:
        return None  # Old checkpoints finish under their original contracts.
    target = Target.model_validate(raw or {'kind': 'ambiguous', 'basis': 'ambiguous'})
    value = target.model_dump(mode='json', exclude_none=True)
    if target.kind == 'current' and snapshot.get('catalog_version') == 2:
        source = current_source(runtime, request, snapshot)
        value['source_message_id'] = source['message_id']
    else:
        if target.kind == 'current':
            value['source_message_id'] = snapshot['input_message_id']
        source = next((r for r in snapshot['requests'] if r['message_id'] == value.get('source_message_id')), None)
    if target.kind in {'request', 'image'}:
        if target.kind == 'request' and source is None:
            raise TaskError('REQUEST_TARGET_NOT_VISIBLE')
        if target.kind == 'image':
            from .image_history import requires_view
            reference = {'message_id': target.source_message_id, 'content_index': target.content_index}
            if snapshot.get('image_reference_version') == 1 and requires_view(runtime, reference):
                raise TaskError('REQUEST_TARGET_IMAGE_REQUIRES_VIEW')
            if target.basis == 'current_input' and target.source_message_id != snapshot['input_message_id']:
                if target.source_message_id != active_request(snapshot):
                    raise TaskError('REQUEST_TARGET_BASIS_INVALID')
                value['basis'] = 'active_request'  # Same focused source, canonical relation.
            actual = next((i for i in snapshot.get('image_results', ())
                           if (i['source_message_id'], i['content_index']) == (target.source_message_id, target.content_index)), None)
            if actual is None:
                from .image_history import recovered
                actual = next((i for i in recovered(runtime)
                    if (i['source_message_id'], i['content_index']) == (target.source_message_id, target.content_index)), None)
            if not actual and not (source and any(i['reference']['content_index'] == target.content_index for i in source.get('images', ()))):
                raise TaskError('REQUEST_TARGET_IMAGE_NOT_FOUND')
            if actual:
                value['source_sha256'] = actual['source_sha256']
                if actual.get('root_task_id'):
                    value['root_task_id'] = actual['root_task_id']
    elif target.kind == 'content':
        value.pop('source_message_id', None)
        matches = [g for g in groups(runtime) if g['artifact_id'] == target.artifact_id and g['revision'] == target.revision
                   and set(target.item_indices) <= {i['item_index'] for i in g['items']}]
        if len(matches) != 1:
            raise TaskError('REQUEST_TARGET_CONTENT_CHANGED')
        value['root_task_id'] = matches[0]['root_task_id']
        from .request_catalog import source_for
        source = source_for(matches[0], snapshot['requests'])
        if snapshot.get('catalog_version') == 2 and source:
            if target.source_message_id != source['message_id']:
                raise TaskError('REQUEST_TARGET_CONTENT_OWNER_MISMATCH')
        if source:
            value['source_message_id'] = source['message_id']
    if target.basis == 'active_request':
        active = active_request(snapshot)
        focus_row = next((r for r in snapshot['requests'] if r['message_id'] == active), None)
        focus_root = focus_row['root_task_id'] if focus_row else next((i.get('root_task_id') for i in snapshot.get('image_results', ())
                                                                     if i['source_message_id'] == active), None)
        same_root = target.kind in {'content', 'image'} and focus_root and focus_root == value.get('root_task_id')
        if not active or value.get('source_message_id') != active and not same_root:
            raise TaskError('REQUEST_TARGET_FOCUS_MISMATCH')
    if source:
        value['source_sha256'] = source['source_sha256']
    result = {'version': 1, 'input_message_id': snapshot['input_message_id'],
              'focus': focus or ('current_request' if target.kind in {'current', 'ambiguous'} else 'selected_target'),
              'execution_task_id': str(runtime.task_id),
              'input_revision': input_revision(runtime, request), 'target': value,
              'status': 'ambiguous' if target.kind == 'ambiguous' else 'resolved'}
    # A target correction is not a user event. It can never lift a restriction.
    if getattr(runtime, 'chat_input_facts', None):
        runtime.checkpoint_base[KEY] = result
        return result
    from .request_window import action_limit, damaged_limit, previous_limit, same_target
    old = binding(runtime) or {}
    previous = old.get('action_limit')
    if damaged_limit(old) or (previous and previous['stage'] is None
            and old.get('input_revision') == result['input_revision'] and action_limit(runtime, request)):
        raise TaskError('REQUEST_TARGET_LIMIT_UNCONFIRMED')
    if old.get('limit_subject') and same_target(old, result):
        result['limit_subject'] = old['limit_subject']
    # A release closes only its original wait. On another source look up
    # that source's own history, never transfer the release or a stale veto.
    if not previous or ('limit_subject' not in result and previous.get('stage', 'explain') is None
            and (previous.get('subject') or {}).get('source_message_id') != value.get('source_message_id')):
        previous = previous_limit(snapshot, value)
    if previous:
        result['action_limit'] = previous
    runtime.checkpoint_base[KEY] = result
    return result


def unresolved(runtime, request):
    from .content_delivery import input_revision
    value = binding(runtime)
    return context(runtime) is not None and (value is None or value.get('status') != 'resolved'
        or value.get('input_revision') != input_revision(runtime, request))


def input_only(runtime):
    selected = binding(runtime) or {}
    snapshot = context(runtime) or {}
    if snapshot.get('catalog_version') != 2 or not selected:
        return False
    # An unresolved target is still correctable. Neither a failed route
    # nor the empty action used by its fallback establishes an operation.
    # freeze_frame records a full frame, including its count (possibly null)
    # and media directive. A delivery list alone is not that decision.
    action = selected.get('action')
    return (not isinstance(action, dict) or not action.get('intent') or 'image_count' not in action
            or not isinstance(action.get('request_context'), dict)
            or not isinstance(action['request_context'].get('media'), dict)
            or not action['request_context']['media']
            or not isinstance(action['request_context'].get('continue_delivery'), bool)
            or (selected.get('rejection') or {}).get('code') == 'IMAGE_WORKFLOW_UNAVAILABLE')


def _registered_source(runtime, reference):
    # Only the current, restored execution owns these records. A followup
    # candidate or an entry in the visible catalog is not an adopted state.
    from .content_objects import objects
    state = runtime.task_execution_state
    if not state:
        return False
    from .content_source import owner_matches
    if not owner_matches(runtime, state):
        return False
    return any(a.id == reference.get('artifact_id') for a in objects(state))


def check_image_execution(runtime, request, call=None):
    """Check target prerequisites only. A selection alone never initiates execution."""
    from .request_window import input_revision
    from services.handlers.chat.content_tools import semantic_intent
    intent = semantic_intent(request, runtime)
    scope = context(runtime) or {}
    selected = binding(runtime) or {}
    if lost_input(runtime, request):
        return ('REQUEST_CONTEXT_READ_UNCONFIRMED', '原请求目录缺失，无法核实本次输入。')
    if ordinary_chat(runtime):
        return None  # Native schema, material and item gates own this call.
    if scope.get('catalog_version') != 2:
        if intent in {'write', 'explain'}:
            return ('IMAGE_GENERATION_NOT_REQUESTED',
                    '本轮用户只要求文字策划、方案或提示词，未创建图片任务。请交付完整文字，等待用户明确要求出图。')
        return None
    if (selected.get('target') or {}).get('kind') in {'current', 'image'}:
        # New draft waits live on confirmation; media tracks saved items only.
        from services.handlers.chat.content_tools import semantic_context
        frame = semantic_context(request, runtime)
        wait = frame.confirmation if frame else None
        if wait and wait.tool == 'generate_image' and (wait.wait_all or wait.wait_for):
            return ('CONTENT_CONFIRMATION_REFERENCE_REQUIRED', '先登记待确认的图片稿，确认对应条目后再执行。')
    if not selected or input_only(runtime) or intent in {'write', 'explain'} or (selected.get('action') is not None
            and (unresolved(runtime, request) or intent not in action_target_contract.IMAGE_EXECUTION_INTENTS)):
        return ('REQUEST_TARGET_IMAGE_EXECUTION_NOT_CONFIRMED',
                '本轮未明确授权生成图片。按当前请求交付文字、展示原图或澄清；不提交图片任务。')
    return None


def check(runtime, request, call, *, root_task_id=None, proposal_arguments=None):
    """Return a correctable rejection before adoption, reuse or dispatch."""
    from .content_delivery import input_revision
    value = binding(runtime)
    if lost_input(runtime, request):
        return ('REQUEST_CONTEXT_READ_UNCONFIRMED', '原请求目录缺失，无法核实本次输入。')
    if context(runtime) is None:
        return None
    # Preserve the existing stateful kernel boundary across catalog aliases.
    # An unrelated operation does not acquire a media target dependency just
    # because its host exposes the same function name.
    stateful = False
    if call['name'] not in {
            'generate_image', 'generate_video', 'save_task_text', 'resume_task_execution', 'read_task_result'}:
        if getattr(runtime, 'chat_input_facts', None):
            return None  # This call does not consume a selected object.
        registry = getattr(runtime, '_chat_turn_registry', None)
        if registry is None:
            from services.tools import build_legacy_catalog
            registry = build_legacy_catalog()
        spec = registry.get(call['name'])
        stateful = spec is not None and 'kernel_state' in spec.effects
        if not stateful:
            return None
    # Registering a freshly authored document is preparation, not an effect.
    try:
        from services.tools.argument_validation import proposal_input
        args = proposal_input(call, proposal_arguments) if call.get('arguments') else {}
    except (ValueError, TypeError, RecursionError):
        return None  # Original argument validation owns malformed payloads.
    if not isinstance(args, dict):
        return None
    if call['name'] == 'generate_image' and 'previous_result_edit' in args and not {
            'source_message_id', 'source_content_index'} <= args.keys():
        return ('REQUEST_TARGET_IMAGE_REFERENCE_REQUIRED', '本次已绑定明确目标。请填写该图的 source_message_id、source_content_index 和 edit_instruction，不以旧的上一轮默认选图代替。')
    ordinary = ordinary_chat(runtime)
    state = getattr(runtime, 'task_execution_state', None)
    reference = args.get('base') if call['name'] == 'save_task_text' else args.get('content_source')
    if ordinary and isinstance(reference, dict) and state:
        from .content_source import owner_matches
        if not owner_matches(runtime, state):
            return ('REQUEST_TARGET_OWNER_MISMATCH', '稿件归属与接回记录不一致。')
    if ordinary:
        # No task or object can be acquired by pointing at an unrelated row.
        # Authenticated candidate calls still cross the fenced handoff RPC.
        if isinstance(reference, dict):
            if state and not _registered_source(runtime, reference):
                return ('CONTENT_SOURCE_UNAVAILABLE', '当前任务没有登记该稿件。')
            if state is None and not any(row['artifact_id'] == reference.get('artifact_id')
                    and row['revision'] == reference.get('revision', row['revision']) for row in groups(runtime)):
                return ('CONTENT_SOURCE_UNAVAILABLE', '请核对实际稿件及版本。')
        return None
    if call['name'] == 'read_task_result':
        state = getattr(runtime, 'task_execution_state', None)
        image = next((a for a in state.artifacts if a.id == args.get('artifact_id') and a.kind == 'image'), None) if state else None
        if image is None:
            return None
        from services.handlers.chat.content_tools import semantic_intent
        from .reducer import digest
        current_steps = {b.step_id for b in state.call_bindings if b.tool_name == 'generate_image'
                         and b.input_sha256 == digest(sorted(getattr(runtime, 'task_direct_seen', ())))}
        if (value and value['input_revision'] == input_revision(runtime, request)
                and str(image.delivery_task_id) == value['execution_task_id'] and image.step_id in current_steps):
            return None  # Delivery of this input's verified result is legitimate.
        if semantic_intent(request, runtime) != 'explain':
            return ('REQUEST_TARGET_EXISTING_RESULT_NOT_REQUESTED', '本次要求实际执行，不能用读取旧图片替代本次交付。查看输入用图片查看接口，执行仍需真实回执。')
    if call['name'] == 'save_task_text' and not args.get('base'):
        # New registrations have no revision target. The native save path
        # resolves message sources and validates every material separately.
        if getattr(runtime, 'chat_input_facts', None) or (
                'document' in args and context(runtime).get('catalog_version') != 2):
            return None
    if unresolved(runtime, request):
        return ('REQUEST_TARGET_UNRESOLVED', '本次目标尚未明确或输入已变化。核对最近需求与方案，不派发历史旧稿；有歧义时询问具体目标。')
    target = value['target']
    from services.handlers.chat.content_tools import semantic_intent
    intent = semantic_intent(request, runtime)
    if call['name'] == 'generate_image' and context(runtime).get('catalog_version') == 2:
        if rejection := check_image_execution(runtime, request, call):
            return rejection
    if (input_only(runtime) and not getattr(runtime, 'chat_input_facts', None)
            and not (call['name'] == 'save_task_text' and target['kind'] == 'content')):
        return ('REQUEST_TARGET_ACTION_REQUIRED', '未能核实原操作，未执行。')
    if call['name'] == 'save_task_text' and target['kind'] != 'content' and semantic_intent(request, runtime) == 'write':
        if args.get('base') or args.get('message_source') or args.get('new_content'):
            return ('REQUEST_TARGET_NEW_DRAFT_REQUIRED',
                    '本次要求新写文字方案。使用document新建，素材放document.items[].materials；'
                    '仅提交新稿，不修订无关旧稿。continue_execution=false。')
    try:
        action_target_contract.validate(semantic_intent(request, runtime), target['kind'])
    except TaskError:
        return (action_target_contract.CODE, action_target_contract.GUIDANCE)
    if (call['name'] == 'save_task_text' and target['kind'] == 'content'
            and ('document' in args or 'message_source' in args)):
        from .content_objects import REVISION_USAGE
        return ('REQUEST_TARGET_REVISION_REQUIRED',
            '本次已选定真实保存稿。须先读取所选完整条目，'
            '再用base和updates修订原稿；不要重新登记整组document或message_source。'
            '仅更新用户指定的条目和字段，保留其他条目、未改规格与素材。'
            '用户只要求修改方案、不出图时continue_execution=false；修改并出图才设为true。' + REVISION_USAGE)
    if call['name'] == 'save_task_text' and target['kind'] == 'content':
        if any(isinstance(update, dict) and update.get('plan_id') for update in args.get('updates', ())):
            from .content_objects import SaveContent, resolve_updates
            from .content_source import state_for
            from .content_update_wire import native_updates
            try:
                draft = SaveContent.model_validate(args if any('item' in update for update in args.get('updates', ())) else native_updates(args))
                resolved = resolve_updates(draft, state_for(runtime, draft.base))
                args = {**args, 'updates': [update.model_dump(mode='json') for update in resolved.updates]}
            except (ValueError, TypeError):
                return ('CONTENT_PLAN_UNAVAILABLE', '方案ID或版本不可用，未保存任何修改。')
        if args.get('shared_block_ops'):
            from .content_source import state_for
            from .content_objects import load
            try:
                _, document, _ = load(state_for(runtime, args['base']), args['base'])
                if set(target['item_indices']) != set(range(1, len(document.items) + 1)):
                    return ('REQUEST_TARGET_SHARED_SCOPE_MISMATCH', '共享内容影响整组方案；请明确选择整组后再修改。')
            except (ValueError, KeyError, TypeError):
                return ('CONTENT_SOURCE_UNAVAILABLE', '共享内容来源未核实，未保存任何修改。')
        updates = args.get('updates')
        if (isinstance(updates, list) and all(isinstance(u, dict) and type(u.get('item_index')) is int for u in updates)
                and not {u['item_index'] for u in updates} <= set(target['item_indices'])):
            return ('REQUEST_TARGET_ITEM_SELECTION_MISMATCH',
                '本次仅选择了条目' + str(target['item_indices']) + '，未保存任何修改。'
                'updates只提交这些条目；其他条目由后台原样保留，不重新填写。')
    if call['name'] == 'read_task_result':
        if target['kind'] == 'content':
            from .content_objects import content_image_receipts
            receipts = content_image_receipts(state)
            tasks = {receipts.get((target['artifact_id'], i), {}).get('image_task_id') for i in target['item_indices']}
            if str(image.source_task_id) not in tasks:
                return ('REQUEST_TARGET_IMAGE_MISMATCH', '已有图片不是本次所选方案条目的结果。')
        elif target['kind'] == 'image':
            actual = next((i for i in context(runtime).get('image_results', ())
                           if (i['source_message_id'], i['content_index']) == (target['source_message_id'], target['content_index'])), None)
            if not actual or actual.get('task_id') != str(image.source_task_id):
                return ('REQUEST_TARGET_IMAGE_MISMATCH', '已有图片不是本次所选结果。')
        elif target['kind'] != 'current':
            return ('REQUEST_TARGET_IMAGE_MISMATCH', '请读取本次明确指定的图片结果。')
        return None
    if target['kind'] == 'request' and (stateful or call['name'] in {'generate_image', 'generate_video'}):
        row = next((r for r in context(runtime)['requests'] if r['message_id'] == target['source_message_id']), None)
        observed = runtime.checkpoint_base.get('_chat_content_tools', {}).get('observed_history', {})
        if row and row.get('text_requires_read') and not all(
                observed.get(f"{row['message_id']}:{index}", {}).get('context_revision') == row['context_revision']
                for index in row['text_part_indices']):
            return ('REQUEST_TARGET_FULL_TEXT_REQUIRED', '所选需求摘要不完整。先读取该消息的完整文字，不能按截断摘要生成。')
    if root_task_id is not None:
        if target['kind'] != 'content' or target.get('root_task_id') != str(root_task_id):
            return ('REQUEST_TARGET_OWNER_MISMATCH', '所选旧任务不属于本次目标。请按最近需求准备新稿，或明确选择用户指定的历史方案。')
        return None
    ref = args.get('base') if call['name'] == 'save_task_text' else args.get('content_source')
    if ref is not None:
        if not isinstance(ref, dict):
            return None
        registered = _registered_source(runtime, ref)
        if registered and target['kind'] != 'content':
            return None
        if registered and ref.get('artifact_id') != target.get('artifact_id'):
            from .content_revision import saved_reference
            saved = saved_reference(runtime, request, target)
            if (saved and saved['artifact_id'] == ref.get('artifact_id')
                    and ref.get('item_index') in target.get('item_indices', ())):
                return None
        if (target['kind'] != 'content' or ref.get('artifact_id') != target.get('artifact_id')
                or (ref.get('revision') is not None and ref['revision'] != target.get('revision'))
                or ref.get('item_index') not in target.get('item_indices', ())):
            return ('REQUEST_TARGET_CONTENT_MISMATCH', '调用引用的方案与本次目标不一致。本次未执行，请使用目标版本，不能改用旧成品。')
    elif call['name'] == 'resume_task_execution':
        source = getattr(runtime, 'task_followup_candidate', None)
        return check(runtime, request, call, root_task_id=(source or {}).get('state', {}).get('root_task_id', ''))
    elif target['kind'] == 'image' and call['name'] == 'generate_image':
        selected = (target['source_message_id'], target['content_index'])
        from .image_history import requires_view
        if context(runtime).get('image_reference_version') == 1 and requires_view(runtime, {
                'message_id': selected[0], 'content_index': selected[1]}):
            return ('REQUEST_TARGET_IMAGE_REQUIRES_VIEW', '尚未核实这张历史图片，先用view_image读取，核对用户要求后选择；本次未派发。')
        draft = args.get('draft')
        if isinstance(draft, dict) and not isinstance(draft.get('materials', ()), (list, tuple)):
            return None
        # An inline draft is another existing public form of a single image
        # request. Validate its actual first supplier input, not the absence of
        # the edit-only shorthand fields. Native draft validation still owns
        # field shapes, permissions, fingerprints and subsequent references.
        inputs = [m.get('reference', {}) for m in draft.get('materials', ())
                  if isinstance(m, dict) and m.get('usage', 'input') == 'input'] if isinstance(draft, dict) else []
        reference = inputs[0] if inputs and isinstance(inputs[0], dict) else {}
        actual = ((reference.get('message_id'), reference.get('content_index')) if isinstance(draft, dict)
                  else (args.get('source_message_id'), args.get('source_content_index')))
        if actual != selected:
            return ('REQUEST_TARGET_IMAGE_MISMATCH', '编辑底图与本次选定图片不同；请复制目标图片引用和本轮编辑要求。')
    elif target['kind'] == 'request' and call['name'] == 'generate_image' and {'edit_instruction', 'previous_result_edit'} & args.keys():
        row = next((r for r in context(runtime)['requests'] if r['message_id'] == target['source_message_id']), None)
        refs = {(i['reference']['message_id'], i['reference']['content_index']) for i in (row or {}).get('images', ())}
        if refs and (args.get('source_message_id'), args.get('source_content_index')) not in refs:
            return ('REQUEST_TARGET_IMAGE_MISMATCH', '编辑底图不属于本次承接的需求；核对该需求的真实图片引用。')
    elif target['kind'] == 'content' and call['name'] in {'generate_image', 'generate_video'}:
        return ('REQUEST_TARGET_CONTENT_REQUIRED', '本次执行已保存方案，请填写绑定版本的 content_source，不另写一份替代稿。')
    return None


def check_display(runtime, request, reference):
    """Viewing source bytes is read-only; delivering an old result has semantics."""
    if context(runtime) is None:
        return
    from services.handlers.chat.content_tools import semantic_intent
    from .content_delivery import input_revision
    value = binding(runtime)
    from services.handlers.chat.existing_image_delivery import action
    if ordinary_chat(runtime):
        return  # show_image checks its own reference.
    elif semantic_intent(request, runtime) != 'explain':
        raise TaskError('REQUEST_TARGET_EXISTING_RESULT_NOT_REQUESTED')
    if (value is None or value['status'] != 'resolved'
            or value['input_revision'] != input_revision(runtime, request)):
        raise TaskError('REQUEST_TARGET_SELECTION_REQUIRED')
    if action(runtime, request) == 'analyze':
        raise TaskError('REQUEST_TARGET_EXISTING_RESULT_NOT_REQUESTED')
    target = value['target']
    if target['kind'] == 'image' and (reference.get('message_id'), reference.get('content_index')) != (
            target['source_message_id'], target['content_index']):
        raise TaskError('REQUEST_TARGET_IMAGE_MISMATCH')
    if target['kind'] == 'request':
        row = next((r for r in context(runtime)['requests'] if r['message_id'] == target['source_message_id']), None)
        if action(runtime, request) == 'display_existing' and len((row or {}).get('images', ())) != 1:
            raise TaskError('REQUEST_TARGET_IMAGE_SELECTION_REQUIRED')
        if not any(image['reference'] == reference for image in (row or {}).get('images', ())):
            raise TaskError('REQUEST_TARGET_IMAGE_MISMATCH')

    if target['kind'] == 'content':
        selected = next((g for g in groups(runtime) if g['artifact_id'] == target['artifact_id']), None)
        if ((ordinary_chat(runtime) or action(runtime, request) == 'display_existing')
                and (selected or {}).get('revision') != target['revision']):
            raise TaskError('REQUEST_TARGET_CONTENT_CHANGED')
        task_ids = {i.get('image_task_id') for i in (selected or {}).get('items', ()) if i['item_index'] in target['item_indices']}
        if not any(i.get('task_id') in task_ids and i.get('task_id') is not None
                   and (i['source_message_id'], i['content_index']) == (reference.get('message_id'), reference.get('content_index'))
                   for i in context(runtime).get('image_results', ())):
            raise TaskError('REQUEST_TARGET_IMAGE_MISMATCH')


async def recover_display_selection(runtime, request, prepared, reference):
    """A main-model read-only choice can recover a failed advisory router.

    Not a fallback to the latest image: the model must name an exact image and
    the same selection, scope and save guards still apply. Genuine ambiguity
    and existing resolved generation choices are never overridden here.
    """
    from .content_delivery import input_revision
    value = binding(runtime)
    if (ordinary_chat(runtime) or not value or value['status'] != 'ambiguous'
            or value.get('rejection', {}).get('code') != 'IMAGE_WORKFLOW_UNAVAILABLE'
            or value['input_revision'] != input_revision(runtime, request)):
        return
    await select(runtime, request, prepared, {'intent': 'explain', 'request_context': {
        'focus': 'selected_target', 'target': {'kind': 'image', 'basis': 'explicit_reference',
            'source_message_id': reference['message_id'], 'content_index': reference['content_index']}}})


def current_image_effects(runtime, request):
    """Shared native evidence, not model success prose or old task results."""
    from .content_delivery import input_revision
    from .reducer import digest
    value = binding(runtime)
    if ordinary_chat(runtime):
        # Current native invocations are scoped to the executor and the
        # processed input set, independent of optional target selection.
        owner = str(runtime.task_id)
    elif value and value['input_revision'] == input_revision(runtime, request):
        owner = value['execution_task_id']
    else:
        return [], False
    state = getattr(runtime, 'task_execution_state', None)
    steps = {b.step_id for b in state.call_bindings if b.tool_name == 'generate_image'
             and b.input_sha256 == digest(sorted(getattr(runtime, 'task_direct_seen', ())))} if state else set()
    # A verified image event publishes the result for the new owner while
    # preserving the submitting owner's receipt and invocation.
    continuation = getattr(runtime, 'task_image_completion', None)
    published = set()
    if state and continuation and continuation.logical_task_id == state.root_task_id:
        published = {(a.step_id, a.source_call_id, f'task:{a.source_task_id}') for a in state.artifacts
                     if a.id in continuation.event_artifact_ids and a.kind == 'image'
                     and a.image_reuse is None and str(a.delivery_task_id) == owner}
    operations = [op for op in state.operations if op.step_id in steps and (
        str(op.owner_task_id) == owner or (
            op.status == 'completed' and str(op.owner_turn_id) == str(runtime.turn_id)
            and (op.step_id, op.invocation_id, op.receipt_ref) in published))] if state else []
    reused = bool(state and any(a.kind == 'image' and a.image_reuse is not None and a.step_id in steps
                     and str(a.delivery_task_id) == owner for a in state.artifacts))
    return operations, reused


def image_status_reply(runtime, request, *, effects=None):
    """Describe only this input's effects, or the explicitly selected old slot."""
    from services.handlers.chat.content_tools import IMAGE_STATUS_NOT_SUBMITTED
    from .content_delivery import input_revision
    value = binding(runtime)
    if value is None or value['input_revision'] != input_revision(runtime, request):
        if not ordinary_chat(runtime):
            return IMAGE_STATUS_NOT_SUBMITTED
        value = None
    if effects is None:
        operations, reused = current_image_effects(runtime, request)
        statuses = {op.status for op in operations}
    else:
        statuses = {op['status'] for op in effects['effects']}
        reused = effects['reused']
    if statuses & {'reserved', 'uncertain'}:
        return '图片请求的受理状态尚未确认，本轮不会重复提交。'
    if 'accepted' in statuses:
        return '图片任务已受理，正在后台处理中。'
    if statuses & {'failed_before_dispatch', 'failed_after_dispatch'}:
        return '本次图片请求未全部成功，请查看具体错误。'
    if statuses and statuses <= {'completed'}:
        return '本次图片任务已完成。'
    if reused:
        return '已复用所选方案的已有图片，本轮没有新增生成。'
    state = getattr(runtime, 'task_execution_state', None)
    target = (value or {}).get('target', {})
    if target.get('kind') == 'content':
        from .content_objects import content_image_receipts
        receipts = content_image_receipts(state)
        selected = [receipts.get((target['artifact_id'], index), {}) for index in target['item_indices']]
        if any(r.get('status') == 'accepted' for r in selected):
            return '所选图片任务仍在处理中，本轮没有新增生成。'
        if selected and all(r.get('status') == 'completed' for r in selected):
            return '所选方案已有完成结果，但本轮尚未提交新的图片任务。'
    return IMAGE_STATUS_NOT_SUBMITTED
