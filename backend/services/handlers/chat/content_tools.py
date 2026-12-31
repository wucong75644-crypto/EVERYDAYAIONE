"""Private discovery and read-only history; existing checkpoint verification."""
from services.task_execution.request_window import projection as request_projection

import copy
import hashlib
import json
import re
from uuid import UUID

from services.tools.catalog import build_tool_catalog
from services.tools.policy import ToolPolicy
from services.tools.spec import Exposure
from services.tools.runtime_context import _check_identity


DISCOVER = 'find_available_tools'
READ = 'read_conversation_text'
from services.task_execution.image_history import TOOL as LIST_IMAGES, SCHEMA as LIST_IMAGES_SCHEMA
CONTROLS = frozenset({DISCOVER, READ, LIST_IMAGES, 'respond_without_execution'})


def planner_controls(runtime):
    from services.task_execution.request_resolution import ordinary_chat, SELECT
    return () if ordinary_chat(runtime) else (SELECT,)


def controls(runtime):
    return CONTROLS.union(planner_controls(runtime))



INPUT_TOOLS = frozenset({'generate_video', 'generate_image', 'code_execute'})
MEDIA_TOOLS = frozenset({'generate_video', 'generate_image'})
STATE = '_chat_content_tools'
MISSING_IMAGE_PROMPT_QUESTION = (
    '这条对话里还没有你提到的原提示词。可以发给我原稿，或告诉我按当前素材重新写一版再生成吗？'
)

def semantic_intent(request, runtime=None):
    """One frozen workflow decision; consumers never reclassify its user words."""
    projection = request_projection(runtime, request)
    if not isinstance(projection, dict):
        return None
    return projection.get('intent')


def semantic_runtime(runtime):
    return getattr(runtime, 'skill_coordination', False) is True








def requests_generated_image_edit(request, *, allow_named_output=False, runtime=None):
    """The existing semantic decision owns the action, including implicit edits."""
    return semantic_intent(request, runtime) == 'edit'


def repeats_delivered_image(runtime, request, calls, blocks=None):
    """A completed display is not another operation, even after recovery."""
    from services.task_execution.content_delivery import input_revision
    from services.task_execution.reference_boundary import for_runtime
    record = (getattr(runtime, 'checkpoint_base', {}) or {}).get('_displayed_image_delivery_v1')
    if (not record or record.get('input_revision') != input_revision(runtime, request)
            or record.get('owner_task_id') != str(runtime.task_id)
            or semantic_intent(request, runtime) != 'explain' or len(calls) != 1
            or calls[0]['name'] != READ):
        return False
    try:
        args = json.loads(calls[0]['arguments'])
        refs = for_runtime(runtime)
        args = refs.arguments(args)
    except (ValueError, TypeError):
        return False
    if blocks is not None and not any(
            b.get('type') == 'image' and b.get('url')
            and b.get('source_message_id') == record['source_message_id']
            and b.get('source_content_index') == record['source_content_index'] for b in blocks):
        return False
    return args == {'show_image': {'message_id': record['source_message_id'],
                                  'content_index': record['source_content_index']}}


def is_single_generated_image_edit(request, runtime=None):
    return semantic_intent(request, runtime) == 'edit' and not any(
        part.type != 'text' for part in request.content)


def repeats_saved_image(request, runtime=None):
    return semantic_intent(request, runtime) == 'repeat'


def regeneration_input(runtime, message_id):
    """Derive a repeat identity only from the delivered and consumed user window."""
    from services.task_execution.user_changes import turn_events
    from services.task_execution.request_window import input_guard
    from services.task_execution.contracts import TaskError
    guard = input_guard(runtime, input_only=True)
    if not guard or not message_id:
        return None
    try:
        guard()
    except TaskError:
        return None
    changes = turn_events(runtime, include_receipt=False)
    if changes:
        return str(changes[-1].event_id)
    return str(message_id)


def image_regeneration_variant(request, evidence=None, runtime=None):
    """Bind a semantic repeat to the authenticated input, never to matching words."""
    text = ' '.join(part.text for part in request.content if part.type == 'text').strip()
    if evidence is not None and (not isinstance(evidence, str) or evidence.strip() != text
                                 or not repeats_saved_image(request, runtime)):
        raise ValueError('CONTENT_IMAGE_REGENERATION_UNCONFIRMED')
    if not repeats_saved_image(request, runtime):
        return None
    try:
        message_id = UUID(str(image_input_id(request)))
    except ValueError:
        if evidence is not None:
            raise ValueError('CONTENT_IMAGE_REGENERATION_UNCONFIRMED') from None
        return None
    return f'regenerate:{message_id}'


IMAGE_NOT_SUBMITTED = '本轮没有提交图片任务。你可以重新发送生成要求。'
IMAGE_STATUS_NOT_SUBMITTED = '本轮尚未提交图片任务。'


IMAGE_CALL_REPAIR = (
    '[Current image action correction] 尚未核实本轮图片任务已受理。已受理或状态未知时不重复提交。'
)


def image_input_id(request):
    return str(getattr(getattr(request, 'context_anchor', None), 'input_message_id', None) or '')


def has_newer_image_input(runtime):
    changes = getattr(runtime.task_user_changes, 'items', ())
    followup = runtime.checkpoint_base.get('_task_followup') or {}
    current = [item for item in changes if str(item.owner_task_id) == str(runtime.task_id)]
    # Adopting a saved plan delivers the initiating message as a steer. Any
    # additional input requires a new authorization rather than using that text.
    return bool(current and (len(current) != 1 or not current[0].delivered
                             or current[0].message_sha256 != followup.get('input_sha256')))


def bind_image_selection(runtime, request, state, reference):
    from services.task_execution import content_objects

    selection = content_objects.ImageContentReference.model_validate(reference)
    evidence = selection.regenerate
    from services.task_execution.request_resolution import ordinary_chat
    if ordinary_chat(runtime):
        from services.task_execution.request_resolution import context, groups
        replaced = (context(runtime) or {}).get('regenerated_source_tasks')
        if replaced and (any(a.id == selection.artifact_id and str(a.source_task_id) in replaced
                             for a in getattr(state, 'artifacts', ())) or any(
                g['artifact_id'] == selection.artifact_id and g.get('creation_task_id') in replaced
                for g in groups(runtime))):
            from services.chat_quotes import text_quotes
            from services.task_execution.selection_offer import current
            grant = current(runtime, request)
            if not ((grant and grant[2].id == selection.artifact_id)
                    or any(q.source_artifact_id == selection.artifact_id for q in text_quotes(request.content))):
                raise ValueError('CONTENT_REGENERATED_SOURCE_AMBIGUOUS')
        if evidence is None:
            return reference, {}
        receipt = content_objects.content_image_receipts(state).get((selection.artifact_id, selection.item_index))
        event = regeneration_input(runtime, image_input_id(request))
        if (not event or not receipt or receipt['status'] != 'completed'
                or getattr(runtime, 'task_image_completion', None) is not None):
            raise ValueError('CONTENT_IMAGE_REGENERATION_UNCONFIRMED')
        previous = [op for op in state.operations if op.status == 'completed'
                    and op.receipt_ref == 'task:' + receipt.get('image_task_id', '')]
        if len(previous) != 1:
            raise ValueError('CONTENT_IMAGE_REGENERATION_UNCONFIRMED')
        operation, = previous
        if str(operation.owner_task_id) == str(runtime.task_id):
            from services.task_execution.reducer import digest
            inputs = {b.input_sha256 for b in state.call_bindings if b.step_id == operation.step_id}
            if not inputs or None in inputs or digest(sorted(runtime.task_direct_seen)) in inputs:
                raise ValueError('CONTENT_IMAGE_REGENERATION_UNCONFIRMED')
        selected = selection.model_dump(mode='json', exclude={'regenerate'}, exclude_none=True)
        return content_objects.repeat_image_reference(state, selected), {'variant_id': f'regenerate:{event}'}
    if getattr(runtime, 'task_image_completion', None) is not None or has_newer_image_input(runtime):
        if evidence is not None:
            raise ValueError('CONTENT_IMAGE_REGENERATION_UNCONFIRMED')
        return reference, {}
    variant = image_regeneration_variant(request, evidence, runtime)
    if variant is None:
        return reference, {}
    selected = selection.model_dump(mode='json', exclude={'regenerate'}, exclude_none=True)
    return content_objects.repeat_image_reference(state, selected), {'variant_id': variant}






def image_execution_request(request, runtime=None):
    """Hold execution narration until a receipt; this never starts a task."""
    from services.task_execution.completion import active_image_effects
    return active_image_effects(runtime, request) is not None


def image_writing_only_request(request, runtime=None):
    return semantic_intent(request, runtime) in {'write', 'explain'}


def _delivery_context(request, runtime):
    return request_projection(runtime, request).get('request_context') or {}


def requested_deliveries(request, runtime=None):
    context = _delivery_context(request, runtime)
    labels = {'video': '视频', 'file': '文件'}
    return {kind: labels[kind] for kind in context.get('deliveries', ()) if kind in labels}


def requires_continued_delivery(request, runtime=None):
    context = _delivery_context(request, runtime)
    return bool(context.get('continue_delivery') or set(context.get('deliveries', ())) - {'document'})


def waits_for_video_confirmation(request, runtime=None):
    projection = request_projection(runtime, request)
    media = (projection.get('request_context') or {}).get('media') or {}
    return media.get('tool') == 'generate_video' and bool(media.get('wait_for') or media.get('wait_all'))


def delivery_evidence(runtime, prepared, blocks, kind):
    """Publication is an output fact. Provider identity only helps avoid a resubmission."""
    if any(block.get('type') == kind and block.get('url') and not block.get('failed') for block in blocks):
        return 'published', True
    candidates = getattr(prepared, 'delivery_candidates', {}).get(kind, ())
    state = getattr(runtime, 'task_execution_state', None)
    operations = [op for op in state.operations
                  if str(op.owner_task_id) == str(runtime.task_id)] if state else []
    if kind == 'video':
        # Only native video receipts use the accepted/completed task protocol.
        statuses = {op.status for op in operations if op.tool_name == 'generate_video' and op.receipt_ref}
        if 'completed' in statuses:
            return 'published', True
        if ('accepted' in statuses or 'generate_video' in getattr(prepared, 'delivery_receipts', ())
                or getattr(prepared, 'video_acceptance_by_task', None)):
            return 'accepted', True
    # A completed invocation with a known output inventory can exclude a
    # delivery. A missing inventory or an unresolved operation cannot.
    completed = set()
    for block in blocks:
        if block.get('type') != 'tool_step' or block.get('tool_name') not in candidates:
            continue
        emitted = block.get('emitted_kinds')
        if block.get('status') != 'completed' or not isinstance(emitted, list) or kind in emitted:
            return None, True
        if block.get('tool_call_id'):
            completed.add((block['tool_name'], block['tool_call_id']))
    return None, any(op.tool_name in candidates and op.status != 'failed_before_dispatch'
                     and (op.status != 'completed' or (op.tool_name, op.invocation_id) not in completed)
                     for op in operations)


def video_receipt_kind(result):
    metadata = getattr(result, 'metadata', {})
    if metadata.get('accepted') is not True or not metadata.get('task_id'):
        return None
    if getattr(getattr(result, 'execution', None), 'replayed', False) or metadata.get('outcome') == 'replay':
        return 'existing'
    return 'new' if metadata.get('outcome') == 'accepted' else None




def retain_delivery_narrative(runtime, request, model_round, text):
    """Keep unresolved prose private to this input, outside messages and public blocks."""
    if runtime is None or not text:
        return
    from services.task_execution.content_delivery import input_revision, MAX_BYTES
    state = checkpoint_state(runtime)
    revision = input_revision(runtime, request)
    previous = state.get('unverified_narrative', {})
    rounds = dict(previous['rounds']) if previous.get('input_revision') == revision else {}
    rounds[str(model_round)] = text
    # Bound internal recovery data independently of the public receipt.
    size = 0
    for key in sorted(rounds, key=int, reverse=True):
        size += len(json.dumps(rounds[key], ensure_ascii=False).encode())
        if size > MAX_BYTES:
            del rounds[key]
    runtime.checkpoint_base[STATE] = {**state, 'unverified_narrative': {
        'input_revision': revision, 'rounds': rounds}}


def video_acceptance_notice(receipts):
    if receipts == {'existing'}:
        return '视频任务此前已受理。'
    if receipts == {'new'}:
        return '视频任务本轮已受理。'
    return '视频任务已受理。'


def delivery_notice(deliveries, attempted):
    return ''.join(
        f'本轮尚未核实{label}的交付状态。' if kind in attempted
        else '本轮未提交视频任务。' if kind == 'video' else '本轮未交付文件。'
        for kind, label in deliveries.items()
    )


def visual_author_request(request, indexed, runtime=None):
    text = '\n'.join(part.text for part in request.content if part.type == 'text')
    return text if indexed or semantic_intent(request, runtime) in {
        'write', 'write_then_submit_images', 'generate', 'edit'} else None


ORDINARY_DRAFT_INSTRUCTION = (
    '[Current ordinary draft delivery]\n'
    '本轮是只创作文字稿件的工具交付分支，不是正文自动登记分支。'
    '通用的“写作可以直接回复”不表示需要先在普通回复中写出完整稿件。'
    '独立的分析、构思或说明可以放在普通回复 content，系统会保留；正式稿件只生成一次，'
    '直接写入 save_task_text 的 text 或 document.items[].blocks[].text。'
    '这些参数中的正文会在生成时同步展示给用户，不需要先发一份正文再复制到保存参数，'
    '也不要在工具提交后再复述同一稿件。'
    '单段完整稿可用 text；多个方案或需要逐方案素材、规格时沿现有 document 结构提交，'
    '仅填写本轮实际需要的字段。保存成功回执前不能宣称已保存。'
    '整份文字已交付时 delivery_complete=true；确需分批时前几批为false，最后一批为true。'
    '本轮只写文字，continue_execution=false，不调用生图工具；保存成功后没有其他要求即可结束。'
)


def ordinary_draft_tools(tools):
    """Clarify this turn's existing delivery, without changing its schema."""
    result = []
    for tool in tools:
        function = tool.get('function', {})
        if function.get('name') != 'save_task_text':
            result.append(tool)
            continue
        tool = copy.deepcopy(tool)
        function = tool['function']
        function['description'] = ORDINARY_DRAFT_INSTRUCTION + '\n' + function['description']
        parameters = function['parameters']
        if 'method_skill_id' in parameters['properties']:
            result.append(tool)
            continue
        parameters['examples'] = [
            {'text': '## 产品静物图提示词\n\n米白色手账本置于窗边，柔和侧光，保留封面真实结构与文字。',
             'delivery_complete': True, 'continue_execution': False},
            *parameters.get('examples', []),
        ]
        result.append(tool)
    return result


def authors_image_plan(request, runtime, frame=None):
    """Use the frozen authoring decision, irrespective of how the user phrases it."""
    intent = semantic_intent(request, runtime)
    if intent == 'write_then_submit_images':
        return True
    if intent != 'write':
        return False
    frame = frame if frame is not None else semantic_context(request, runtime)
    return frame is not None and frame.image_plan is True


def authored_text_request(request, runtime=None):
    """Ordinary numbered answers are not execution artifacts."""
    return semantic_intent(request, runtime) in {'write', 'write_then_submit_images'}


# Historical v1 delivery contracts; current preparation never selects these paths.
REFERENCE_TEXT_INSTRUCTION = (
    '[Reference prompt delivery]\n'
    '直接按已激活方法要求流式输出完整 Markdown 正文。保留参考图判断、各方案的方案内容、'
    '视觉设定、参考图使用方式，以及完整生图提示词和负面提示词；保留原版编号和全部限制。'
    '后台在正文完成后校验、保存并生成可引用编号，本轮无需调用保存工具，也不要把正文改写成保存参数。'
    '用户对新稿设置的后续确认条件由后台从真实请求绑定到保存稿，不在正文之外提交JSON或调用保存工具。'
)

from services.task_execution.content_block_contract import guidance as _content_delivery_guidance
CONTENT_DELIVERY_INSTRUCTION = _content_delivery_guidance()


PLAIN_IMAGE_TEXT_INSTRUCTION = (
    '[Image prompt delivery]\n'
    '按用户要求交付方案，用同级编号标题分开各项。每项最终生图提示词及其全部执行限制'
    '写在一个独立的 ```prompt 代码块中；方案说明放在块外。整组比较、总结或追问放在'
    '单独同级的无编号标题下，避免混入最后一项提示词。后台保存正文和原编号，无需调用保存工具。'
    '若用户设置了后续确认条件，改用save_task_text的confirmation保存整组，不适用此正文快路径。'
)


def prefers_reference_text(request, runtime, *, saved_source_available=False, server_image_plan=False):
    """Only a verified, fresh writing phase may use host text registration."""
    from services.task_execution.direct_loop import active_image_methods
    from services.task_execution.methods import REFERENCE_PROMPTS_PROFILE

    if (server_image_plan or saved_source_available or image_execution_request(request, runtime)
            or requires_continued_delivery(request, runtime) or getattr(runtime, 'task_image_completion', None) is not None
            or getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
            or getattr(runtime, '_steer_messages', ())):
        return False
    methods = active_image_methods(runtime)
    return len(methods) == 1 and next(iter(methods.values()))[0] == REFERENCE_PROMPTS_PROFILE


def prefers_plain_image_text(request, runtime, *, saved_source_available=False, server_image_plan=False):
    """Fresh prompt writing is host-registered using the frozen semantic intent."""
    from services.task_execution.direct_loop import active_image_methods
    from services.task_execution import item_confirmation
    if (server_image_plan or saved_source_available or selects_previous_item(request, runtime) or active_image_methods(runtime)
            or requires_continued_delivery(request, runtime)
            or getattr(runtime, 'task_image_completion', None) is not None):
        return False
    media = item_confirmation.directive(request, runtime)
    return semantic_intent(request, runtime) == 'write' and not (media.wait_for or media.wait_all)






def selects_previous_item(request, runtime=None):
    from services.task_execution.action_target_contract import uses_saved_protocol
    frame = semantic_context(request, runtime)
    return uses_saved_protocol(semantic_intent(request, runtime), frame.target.kind if frame and frame.target else None)


def revises_saved_item(request, runtime=None):
    frame = semantic_context(request, runtime)
    return (semantic_intent(request, runtime) in {'write', 'write_then_submit_images'}
            and frame is not None and frame.target is not None and frame.target.kind == 'content')




def unconfirmed_image_reply(text, has_calls, *, structured_status=False):
    if has_calls:
        return ''
    # This path has no accepted operation. Never publish speculative acceptance
    # prose and then contradict it; authored drafts use the content path instead.
    if structured_status:
        return IMAGE_STATUS_NOT_SUBMITTED
    return text + '\n\n' + IMAGE_NOT_SUBMITTED if text.strip() else IMAGE_NOT_SUBMITTED


def checkpoint_state(runtime):
    task_id = str(runtime.task_id)
    checkpoint = runtime.checkpoint_base
    state = checkpoint.get(STATE) or {}
    if state.get('task_id') == task_id:
        return state

    # Followup adoption preserves the previous owner's top-level state and
    # stores this turn's discoveries in the authenticated input checkpoint.
    if checkpoint.get('_task_followup'):
        initial = checkpoint.get('_task_followup_input_checkpoint') or {}
        state = initial.get(STATE) or {}
        if state.get('task_id') == task_id:
            return state
    return {'task_id': task_id}


def enabled(runtime, context):
    from services.task_execution.model_directed import enabled as model_directed
    return bool(model_directed(runtime) and context.execution_mode == 'interactive'
                and context.context_scope == 'user' and context.personal_context_allowed)


def uses_server_image_plan(prepared):
    workflow = getattr(prepared, 'ecom_workflow', None)
    return (workflow is not None and workflow.value is not None
            and workflow.value.kind == 'main_images' and workflow.server_selected())


class InputContractError(ValueError):
    """A host-defined public code without argument values or tool output."""


def validate_model_input(name, arguments, *, server_image_plan=False):
    legacy_fields = {'chat_input', 'chat_text_source', 'source_prompt'}
    if name == 'image_agent' or (isinstance(arguments, dict) and legacy_fields.intersection(arguments)):
        raise InputContractError('CONTENT_INPUT_PATH_RETIRED')
    if name not in MEDIA_TOOLS:
        return
    if name == 'generate_image' and server_image_plan:
        if not isinstance(arguments, dict) or set(arguments) != {'plan_source'}:
            raise InputContractError('ECOM_PLAN_SOURCE_REQUIRED')
        return
    if isinstance(arguments, dict) and 'plan_source' in arguments:
        raise InputContractError('CONTENT_INPUT_PATH_RETIRED')
    if not isinstance(arguments, dict) or 'content_source' not in arguments:
        raise InputContractError('CONTENT_SOURCE_REQUIRED')
    if set(arguments) != {'content_source'}:
        raise InputContractError('CONTENT_ARGUMENT_CONFLICT')


def schema(name, description, properties, required=()):
    return {'type': 'function', 'function': {'name': name, 'description': description,
        'parameters': {'type': 'object', 'additionalProperties': False,
                       'properties': properties, 'required': list(required)}}}


def material_candidates(images):
    return [image.reference.model_dump(mode='json', exclude_none=True) for image in images[:16]]


READ_MODE_GUIDANCE = (
    '若当前输入中已能看清原图，直接使用现有图片及引用。仅在需要查看未见的图片时用 view_image，无需重复读取同一已可见图片。'
    '每次只选一种读取方式。content_source、view_image、show_image、image_task_id、image_task_status 各自单独传。'
    '按消息读取时可传 message_id，并在 list_images=true、text_exact、text_exacts 中至多选一个。'
)


from services.task_execution.content_objects import ContentReadReference

READ_SCHEMA = schema(READ, '在当前会话固定历史中读取资料。修订已保存提示词时用content_source读取指定版本的完整条目及format_contract；'
                 '每个待修改条目均须先成功读取。后台记录当前输入、版本和条目；历史摘要不能代替读取。'
                 '按原图重做用image_task_id读取所选成图的原始输入、实际提示词和规格。查询当前任务内已登记的图片受理或结果用image_task_status。'
                 '用message_id查看指定消息。定位历史图时设list_images=true，仅返回图片分组和定位。图片序号只在所属消息或成果组内有效，仍有多个候选时请用户选择。'
                 '最近目录不是全部历史；未列出不代表不存在。历史图按实际来源核实后选择其image_ref。'
                 '核图和展示分别使用本次定义中提供的参数，复制所选图片的reference。核图只供模型分析，不向用户发图；实际展示成功并保存本轮图片内容块才算交付。只读动作不会提交生成。'
                 'text_exact/text_exacts读取逐字片段。'
                 '执行已登记稿件时把其content_source交给目标工具。' + READ_MODE_GUIDANCE,
           {'content_source': ContentReadReference.model_json_schema(),
            'view_image': {'type': 'object', 'x-reference-kind': 'image', 'additionalProperties': False,
                           'required': ['message_id', 'content_index'],
                           'properties': {'message_id': {'type': 'string'}, 'content_index': {'type': 'integer'}}},
            'show_image': {'type': 'object', 'x-reference-kind': 'image', 'additionalProperties': False,
                           'required': ['message_id', 'content_index'],
                           'properties': {'message_id': {'type': 'string'}, 'content_index': {'type': 'integer'}}},
            'image_task_id': {'type': 'string'}, 'image_task_status': {'type': 'string'}, 'list_images': {'type': 'boolean'}, 'message_id': {'type': 'string'}, 'text_exact': {'type': 'string', 'minLength': 1, 'maxLength': 20000},
            'text_exacts': {'type': 'array', 'minItems': 1, 'maxItems': 100, 'uniqueItems': True,
                            'items': {'type': 'string', 'minLength': 1, 'maxLength': 20000}},
})
READ_PARAMETERS = READ_SCHEMA['function']['parameters']
READ_PARAMETERS['oneOf'] = [
    {'type': 'object', 'required': [key], 'additionalProperties': False,
     'properties': {key: {}}}
    for key in ('content_source', 'view_image', 'show_image', 'image_task_id', 'image_task_status')
] + [
    {'type': 'object', 'required': [key], 'additionalProperties': False,
     'properties': {'message_id': {}, key: {'const': True} if key == 'list_images' else {}}}
    for key in ('list_images', 'text_exact', 'text_exacts')
] + [
    {'type': 'object', 'additionalProperties': False, 'properties': {'message_id': {}}},
]


def _browse(*args, **kwargs):
    from .catalog_browse import browse
    return browse(*args, **kwargs)


def _usage(*args, **kwargs):
    from .catalog_usage import usage
    return usage(*args, **kwargs)


def _recovery(*args, **kwargs):
    from .catalog_recovery import recovery
    return recovery(*args, **kwargs)


CATALOG_READERS = {'browse': _browse, 'usage': _usage, 'recovery': _recovery}
DISCOVERY_SCHEMA = schema(
    DISCOVER,
    '查找当前可用工具。单传 query（精确工具名或简短目标）查找候选。'
    '未命中时缩短为动作和对象，或改用分类浏览。check_next_turn 需等待下一轮定义，不能直接调用。'
    '只读浏览用 mode=browse，省略 category 列分类，传返回的分类列工具。'
    '续页保持原分类并传 next_cursor 为 cursor。'
    '查用法与示例用 mode=usage、tool（工具名），可指定 action（动作名）。'
    '同名工具在不同轮次的字段可能变化。以当前parameters为准，示例中的合成引用不能照抄。'
    '工具名用于调用和工具范围，capability 是已登记能力标识，仅在方法确实依赖时填写，不可猜测。'
    '本轮控制工具可用精确名称查询当前参数。查询不会授予权限。'
    '查恢复案例用 mode=recovery、tool、error_code（公开错误标识），可指定 action 和原调用 call_id。'
    '未派发的参数错误按回执修正；已受理、状态未知或纠错次数耗尽时不要重新提交。'
    '分开查询。浏览和查例不加载工具、不查单、不重发，调用以实际提供的定义为准。',
    {'query': {'type': 'string', 'minLength': 1, 'maxLength': 160},
     'mode': {'type': 'string', 'enum': list(CATALOG_READERS)},
     'tool': {'type': 'string', 'minLength': 1, 'maxLength': 160},
     'action': {'type': 'string', 'minLength': 1, 'maxLength': 160},
     'error_code': {'type': 'string', 'minLength': 1, 'maxLength': 160},
     'call_id': {'type': 'string', 'minLength': 1, 'maxLength': 256},
     'category': {'type': 'string', 'minLength': 1, 'maxLength': 128},
     'cursor': {'type': 'string', 'minLength': 1, 'maxLength': 256}},
)


def lookup_error(args):
    """The native and replay paths also enforce the current control contract."""
    from services.tools.model_contracts import offered_argument_error
    parameters = DISCOVERY_SCHEMA['function']['parameters']
    rejection = offered_argument_error(DISCOVER, args, parameters)
    if rejection:
        return {'ok': False, **json.loads(rejection)}
    mode = args.get('mode')
    if mode == 'recovery':
        fields = {'mode', 'tool', 'action', 'error_code', 'call_id'}
    elif mode == 'usage':
        fields = {'mode', 'tool', 'action'}
    elif mode == 'browse':
        fields = {'mode', 'category', 'cursor'}
    elif mode is None:
        fields = {'query'}
    else:
        fields = {'mode'}
    if (mode is None and 'query' not in args) or (mode is not None and mode not in CATALOG_READERS):
        field = 'mode'
    elif mode in ('usage', 'recovery') and not args.get('tool', '').strip():
        field = 'tool'
    elif mode == 'recovery' and not args.get('error_code', '').strip():
        field = 'error_code'
    elif mode == 'recovery' and 'call_id' in args and not args['call_id'].strip():
        field = 'call_id'
    elif mode in ('usage', 'recovery') and 'action' in args and not args['action'].strip():
        field = 'action'
    else:
        field = next((key for key in args if key not in fields), None)
    if field is None:
        return None
    return {'ok': False, 'code': 'MODEL_TOOL_ARGUMENTS_INVALID', 'field': field,
            'submission_state': 'not_dispatched', 'message': DISCOVERY_SCHEMA['function']['description']}


SCHEMAS = (
    DISCOVERY_SCHEMA,
    READ_SCHEMA,
    LIST_IMAGES_SCHEMA,
)

def _authoring_schema(value):
    """Keep the fixed storage protocol version out of model-authored documents."""
    if isinstance(value, list):
        return [_authoring_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: _authoring_schema(item) for key, item in value.items()}
    if result.get('title') == 'ContentDocument':
        result.get('properties', {}).pop('version', None)
        result['required'] = [key for key in result.get('required', ()) if key != 'version']
    # JSON examples are input objects, not schema nodes. Keep them aligned too.
    if isinstance(result.get('document'), dict):
        result['document'].pop('version', None)
    return result


def model_tools(tools, *, selected_saved=False, selectable_source_images=False, saved_text_available=False, server_image_plan=False, reuse_source=False, revise_saved=False, first_delivery=False, current_images=(), inline_image=False, generated_image_edit=False, single_image_edit=False, inline_only=False, previous_image_reference=None, planned_image_count=None, image_reference_catalog=None, writing_new=False, execution_requested=False):
    """Project the one entry contract selected by the current workflow."""
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    from services.task_execution.content_objects import ContentReference, ImageContentReference, selection_parameters
    result=[]
    for original in tools:
        name=original.get('function',{}).get('name')
        if name == 'plan_ecommerce_images':
            tool = copy.deepcopy(original)
            parameters = tool['function']['parameters']
            if planned_image_count is not None:
                parameters['properties'].pop('image_count', None)
                tool['function']['description'] += f' 本轮逐图方案项总数已由后台按用户要求确定为{planned_image_count}，不要重复填写image_count。'
            else:
                parameters['oneOf'] = [{**form, 'required': [*form['required'], 'image_count']}
                    if 'references' in form.get('required', ()) else form for form in parameters['oneOf']]
            result.append(tool)
            continue
        if server_image_plan and name == 'save_task_text':
            # This workflow's native planner owns authoring and publication.
            continue
        if inline_only and name == 'save_task_text':
            # The inline entry already saves its draft atomically.
            continue
        if name == 'save_task_text':
            from services.task_execution.content_objects import save_schema
            original = save_schema(None)
            original = copy.deepcopy(original)
            original['function']['parameters'] = _authoring_schema(original['function']['parameters'])
            from services.task_execution.content_block_contract import examples
            original['function']['parameters']['examples'] = examples(execution_requested=execution_requested)
        if name == 'save_task_text' and not server_image_plan and (
                reuse_source or revise_saved or first_delivery
                or writing_new or (current_images and not saved_text_available)):
            # Project the same backend action. The first turn has no historical
            # source to recover; an explicit follow-up already has its source.
            tool = copy.deepcopy(original)
            function = tool['function']
            parameters = function['parameters']
            saved_revision = reuse_source or revise_saved or selected_saved
            excluded = {'document', 'text'} if saved_revision else {'base', 'updates', 'shared_block_ops', 'message_source'}
            if revise_saved or selected_saved:
                excluded.add('message_source')
            if revise_saved or selected_saved or reuse_source:
                from services.task_execution.content_block_contract import guidance, revision_examples
                function['description'] = guidance()
                parameters['examples'] = revision_examples()
                for example in parameters['examples']:
                    example.update(delivery_complete=True, continue_execution=execution_requested)
            elif first_delivery or writing_new:
                from services.task_execution.content_block_contract import guidance, examples
                parameters['examples'] = examples(execution_requested=execution_requested)
                function['description'] = guidance()
            if current_images and not saved_revision and 'document' in parameters['properties']:
                refs = ModelReferenceBoundary(image_reference_catalog).value(material_candidates(current_images))
                # A method choice removes whole-draft examples. Keep the material
                # fragment on the authoring tool without selecting a method or binding a file.
                material = {'reference': refs[0], 'role': '产品参考图', 'usage': 'input'}
                function['description'] = (
                    '本轮上传图可见不等于已绑定。用原图生成时，每个用图方案都要在 document.items[].materials '
                    '填写所选素材，即使本轮只写方案、选稿后再生图。只写在正文里不会传图。'
                    '仅已确认的共享素材可省略继承。只供分析的图用analysis。'
                    '从本轮目录按实际用途选择：' + json.dumps(refs, ensure_ascii=False)
                    + '。单稿字段示例（不默认选图）：' + json.dumps({'materials': [material]}, ensure_ascii=False)
                    + '。\n' + function['description'])
                sample = next((copy.deepcopy(e) for e in reversed(parameters.get('examples', ()))
                               if e.get('document', {}).get('items')), None)
                if sample is not None:
                    for item in sample['document']['items']:
                        item['materials'] = [copy.deepcopy(material)]
                    if len(refs) > 1:
                        sample['document']['items'][0]['materials'].append({
                            'reference': refs[1], 'role': '其他图的风格参考', 'usage': 'input'})
                    parameters.setdefault('examples', []).append(sample)
            if saved_text_available:
                from services.task_execution.content_objects import IMAGE_REVISION_GUIDANCE
                function['description'] += ' 调用generate_image时，' + IMAGE_REVISION_GUIDANCE
            for key in excluded:
                parameters['properties'].pop(key, None)
            forms = [rule for rule in parameters.pop('oneOf', ())
                if set(rule.get('required', ())) <= parameters['properties'].keys()]
            if len(forms) == 1:
                parameters['required'] = forms[0]['required']
            else:
                parameters['oneOf'] = forms
            parameters['allOf'] = [rule for rule in parameters.get('allOf', ())
                if not set(rule.get('if', {}).get('required', ())) & excluded]
            if not parameters.get('allOf'):
                parameters.pop('allOf', None)
            # Definitions for other forms can include long reference/patch schemas.
            # Only publish definitions reachable from the advertised arguments.
            definitions = parameters.pop('$defs', {})
            pending = [parameters]
            reachable = {}
            while pending:
                node = pending.pop()
                if isinstance(node, dict):
                    ref = node.get('$ref', '').removeprefix('#/$defs/')
                    if ref in definitions and ref not in reachable:
                        reachable[ref] = definitions[ref]
                        pending.append(definitions[ref])
                    pending.extend(node.values())
                elif isinstance(node, list):
                    pending.extend(node)
            if reachable:
                parameters['$defs'] = reachable
            result.append(tool)
            continue
        if name=='image_agent':continue
        if name not in INPUT_TOOLS:
            result.append(original);continue
        if name == 'code_execute' and not saved_text_available:
            result.append(original);continue
        tool=copy.deepcopy(original);parameters=tool['function']['parameters']
        if name == 'generate_image' and server_image_plan:
            plan = parameters['properties'].get('plan_source')
            if plan is not None:
                tool['function']['parameters'] = {'type': 'object', 'additionalProperties': False,
                    'properties': {'plan_source': plan}, 'required': ['plan_source']}
                tool['function']['description'] = (
                    '使用已保存的服务器主图策划的 plan_source 异步生成一张图片。'
                    '受理后由页面展示进度和结果。'
                )
                result.append(tool)
            continue
        source = ImageContentReference if name == 'generate_image' else ContentReference
        selection = selection_parameters(source)
        if source is ImageContentReference and not selectable_source_images:
            selection['properties'].pop('source_image_indices')
            selection['properties'].pop('without_reference')
        parameters.setdefault('properties', {})['content_source'] = selection
        # Old source locators are read-only recovery proofs, never a new model input.
        parameters['properties'].pop('source_prompt',None)
        constraints={key:parameters.pop(key) for key in ('required','anyOf','oneOf','allOf','not','dependentRequired') if key in parameters}
        if name in MEDIA_TOOLS:
            tool['function']['parameters'] = {'type': 'object', 'additionalProperties': False,
                'properties': {'content_source': parameters['properties']['content_source']}, 'required': ['content_source']}
            media = '一张图片' if name == 'generate_image' else '一段短视频'
            tool['function']['description'] = (
                f'异步生成{media}。执行已有稿件时，按标题、序号或最近修订从成果目录选中条目。'
                '后台逐字读取选中条目的原文及已确定的执行规格；受理后由页面展示进度和结果。'
                + (' 已绑定的图自动复用。继续其余条目时跳过已有受理或结果的项；用户明确换图时只替换此次参考图。'
                   '用户明确要求重做已完成项时，使用同一 content_source 并在 regenerate 填写重做要求。查询或重试原单时省略。'
                   '每次调用处理一张图。多张已选且相互独立的图片按条目顺序在同一轮提交各自的调用。'
                   if name == 'generate_image' else '直接把该条的content_source作为同名参数提交，无需重新保存。生成时长 10 秒，仅接受文字脚本，不传图片素材；不支持视频剪辑。')
            )
            if name == 'generate_image':
                from services.task_execution.content_objects import IMAGE_REVISION_DETAILS, image_call_guidance
                tool['function']['description'] = (
                    image_call_guidance(inline=inline_image) + IMAGE_REVISION_DETAILS
                    + tool['function']['description'])
            if name == 'generate_image' and reuse_source:
                tool['function']['description'] += (
                    ' 这轮要沿用已有原稿。目录未定位时先查会话原文；'
                    '找不到或无法唯一确定时请用户提供或选择，不另写一份替代。'
                    '用户指定当前上传图片时，从本轮图片引用中绑定该图。'
                )
            if name == 'generate_image' and inline_image:
                from services.task_execution.inline_image_action import InlineRequest, SingleImageEdit

                if single_image_edit or generated_image_edit:
                    tool['function']['parameters'] = SingleImageEdit.model_json_schema()
                    tool['function']['description'] = (
                        '编辑用户明确指定的图片（本轮附件底图或已有成图）。按用户指代找到确切的图片，'
                        '从该图的 reference 原样复制 message_id 和 content_index 到对应字段。'
                        '第一张指会话中的成图顺序。content_index 是消息内的位置。'
                        '定位缺失时先读取会话图片，定位不唯一时请用户选择。'
                        'edit_instruction 写明本轮修改和保留的要求，画布规格由后台依据用户消息与底图确定。'
                        '“刚才生成的图”“再改”沿用最近已完成的相关结果；明确说原图或指定较早图片时按该指代选图，不混用上一轮输入和输出。'
                        '本轮明确指定附件底图时，可整理为直接执行的修改指令，不凭空补商品身份、材质、功能或营销参数；后台核验图片绑定，不覆盖你的编辑指令。'
                        '本工具保存编辑要求并提交一次。'
                    )
                    from services.task_execution.inline_image_action import EDIT_GUIDANCE
                    tool['function']['description'] += ' ' + EDIT_GUIDANCE
                    if previous_image_reference:
                        tool['function']['description'] += (
                            ' 上一轮唯一已完成结果的候选引用（仅按用户指代选择，不是强制底图）：'
                            + json.dumps(ModelReferenceBoundary(image_reference_catalog).value(previous_image_reference), ensure_ascii=False))
                    result.append(tool)
                    continue
                projected = tool['function']['parameters']
                draft, definitions = InlineRequest.parameters(parameters['properties'])
                projected.pop('required')
                projected['properties']['draft'] = draft
                projected['oneOf'] = [{'required': ['content_source']}, {'required': ['draft']}]
                if definitions:
                    projected['$defs'] = definitions
                tool['function']['description'] += (
                    '用户指定已有提示词时先定位原稿，找不到就请用户补充。'
                    '按draft.materials的字段说明绑定所用图片。'
                    '画布与分辨率由后台依据用户明确要求、编辑底图和默认规则确定；'
                    '用户未明确规格时，不在draft.body或draft.options自行声明比例、像素或分辨率。'
                    '尺寸字段仅按draft.options定义填写。'
                    '新图由系统保存原稿并提交，不需要先调用save_task_text。'
                    '只改提示词时使用保存工具；多张图或已有策划继续用content_source。'
                )

        else:
            if constraints:
                parameters['anyOf']=[constraints,{'required':['content_source',*[key for key in constraints.get('required',[]) if key!='prompt']]}]
            tool['function']['description'] += '使用已保存正文时传 content_source，并在代码中读取 chat_source_text。'
        result.append(tool)
    return result


def discovery_key(query: object) -> str:
    term = query.strip() if isinstance(query, str) else ''
    if not 1 <= len(term) <= 160:
        raise ValueError('CHAT_TOOL_QUERY_INVALID')
    return term.casefold()


def discover(context, query, blocked=(), *, registry=None):
    return discover_by_key(context, discovery_key(query), blocked, registry=registry)


# Compatibility only. New terms belong to their registered action.
_LEGACY_ALIASES = {
    'generate_image': ('生图', '换背景', '改图', '修图', '抠图', '做图'),
    'file_delete': ('删除文件', '删文件', '删除一个文件', '删除这个文件'),
    'restore_file': ('恢复文件', '找回文件', '撤销删除'),
    'file_search': ('找文件', '搜索文件', '查找文件'),
    'code_execute': ('word', 'docx', '沙盒', '导出报告', '分析文件', '读取文件', '查看文件', '文件分析', '表格分析', '核对表头'),
    'web_search': ('搜索网页', '上网查', '网上找', '搜索互联网'),
    'manage_scheduled_task': ('定时任务', '定时提醒'),
}
_LEGACY_OBJECTS = {'generate_video': ('视频', '短片', 'video'), 'generate_image': ('图片', 'image')}
_LEGACY_ACTION_ALIASES = {'manage_scheduled_task': {'create': ('设置提醒',)}}


def _legacy_score(spec, description, query, words, actions, terms):
    """Prefer a leading alias over incidental mentions in other legacy entries."""
    aliases = _LEGACY_ALIASES.get(spec.name, ())
    for action, bound_aliases in _LEGACY_ACTION_ALIASES.get(spec.name, {}).items():
        if actions and action in actions:
            aliases += bound_aliases
    if aliases and any(term.startswith(aliases) for term in terms):
        return 2, 4
    objects = _LEGACY_OBJECTS.get(spec.name, ())
    score = len(words.intersection(spec.name.split('_')).difference(objects))
    score += 4 * sum(alias in query for alias in aliases)
    if len(query) >= 2:
        text = description.casefold()
        # Existing schemas use separate exclusion and template sections.
        if objects or query in text:
            positive = text.partition('不要用于：')[0]
            for obj in objects:
                if obj in terms:
                    return 2, 4
                # A bare media noun embedded in another phrase is insufficient.
                # Check the complete remaining phrase against the supported use.
                rest = query.removesuffix(obj).removeprefix(obj).strip()
                if rest and rest != query and rest in positive.partition('\n')[0]:
                    return 1, 4
            if any(query in paragraph for paragraph in positive.split('\n\n') if '范本:' not in paragraph):
                score += 2
    return (1, score) if score else (0, 0)


def _reviewed_rank(entry, query):
    # Never compose an action from one entry with an object from another.
    # Bare objects and standalone verbs are exact search terms, not evidence
    # for every longer phrase that mentions them.
    for action in entry.actions:
        for obj in entry.objects:
            if ((query.startswith(action) and obj in query[len(action):])
                    or query.endswith((obj + action, obj + ' ' + action))):
                return 4
    if query in entry.purposes or query in entry.aliases:
        return 3
    if query in entry.actions or query in entry.objects:
        return 2
    return 0


def offer_summary(description):
    return description.splitlines()[0][:240]


def visible_offer(spec, context, *, registry, policy, blocked, offers):
    """Project a searchable/browsable summary against sampled and current permissions."""
    from services.tools.model_contracts import describe_offer
    # Existing domain-specific entrypoints retain their own routing prerequisites.
    if (spec.exposure is not Exposure.PUBLIC or spec.name in blocked
            or spec.name in {'plan_ecommerce_images', 'get_conversation_context', 'image_agent'}
            or not registry.check_access(spec.name, context, policy=policy).allowed):
        return None
    actions = policy.offered_actions(spec, context)
    # Search only the actions shared by the sampled and live definitions.
    # Apply this before scoring so a withdrawn action cannot consume a slot.
    properties = None
    sampled = offers.get(spec.name) if offers is not None else None
    if sampled is not None:
        properties = sampled.get('parameters', {}).get('properties', {})
        if actions is not None:
            sent = properties.get('action', {}).get('enum', ())
            actions = {key: value for key, value in actions.items() if key in sent}
    description = describe_offer(spec, context, actions)
    if description is None:
        return None
    if sampled is not None and actions is None:
        summary = sampled.get('description') or description
        for key, _, guidance in spec.policy_rules.optional_effects:
            if key not in properties or guidance not in description:
                summary = summary.replace(guidance, '')
        description = summary
    description = description or spec.name
    return description, actions, properties


def discover_by_key(context, query: str, blocked=(), *, registry=None, offers=None):
    # Length applies before casefold, which may expand Unicode characters.
    registry = registry or build_tool_catalog()
    policy = ToolPolicy(registry)
    # Syntactic, independent of whether a hidden tool with this name exists.
    identifier = re.fullmatch(r'[a-z0-9_.-]*[_.-][a-z0-9_.-]*', query)
    # Retain the full search key, and recognize additional list elements for
    # recall only. Never parse the user message or infer an execution order.
    terms = (query,)
    if not identifier:
        parts = re.split(r'[,，、;；+&]|以及|并且|并|和|与|或|\b(?:and|or)\b', query)
        if len(parts) > 1 and all(part.strip() for part in parts):
            terms += tuple(part.strip() for part in parts)
    words = set(re.findall(r'[a-z0-9]+', query))
    matches = []
    exact_matches = []
    leading_alias = False
    for spec in registry.specs():
        exact = query in (spec.name.casefold(), spec.capability)
        if not exact and (identifier or exact_matches):
            continue
        visible = visible_offer(spec, context, registry=registry, policy=policy, blocked=blocked, offers=offers)
        if visible is None:
            continue
        description, actions, properties = visible
        if exact:
            exact_matches.append({'name': spec.name, 'description': offer_summary(description)})
            continue
        rank = score = 0
        if spec.discovery:
            entries = registry.discovery_entries(spec, context, actions=actions)
            if properties is not None and spec.policy_rules.optional_effects:
                entries = [e for e in entries if e.action is None or e.action in properties]
            rank = max((_reviewed_rank(entry, term) for entry in entries for term in terms), default=0)
            if rank:
                rank += 1  # Reviewed matches precede both legacy tiers.
        # Existing single-action aliases retain their prefix and negation handling.
        if not spec.discovery or (not rank and spec.name in _LEGACY_ALIASES and actions is None
                                  and not spec.policy_rules.optional_effects):
            rank, score = _legacy_score(spec, description, query, words, actions, terms)
            leading_alias |= rank == 2
        if rank:
            matches.append((-rank, -score, spec.name, offer_summary(description)))
    if exact_matches:
        return exact_matches[:5]
    if leading_alias:
        matches = [m for m in matches if m[0] < -1]
    return [{'name': name, 'description': description}
            for _, _, name, description in sorted(matches)[:5]]


def select_text_fragments(messages, arguments):
    """Read literal quotes; a history read never creates an execution binding."""
    from services.handlers.chat_content_bundle import bundle
    if 'text_exact' in arguments and 'text_exacts' in arguments:
        raise ValueError('CHAT_SOURCE_SELECTION_CONFLICT')
    if not {'text_exact', 'text_exacts'}.intersection(arguments):
        return []
    texts = arguments.get('text_exacts') if 'text_exacts' in arguments else [arguments['text_exact']]
    if (not isinstance(texts, list) or not 1 <= len(texts) <= 100
            or any(not isinstance(text, str) or not 1 <= len(text) <= 20000 for text in texts)
            or len(set(texts)) != len(texts)):
        raise ValueError('CHAT_SOURCE_TEXT_INVALID')
    if sum(len(text.encode()) for text in texts) > 100000:
        raise ValueError('CHAT_SOURCE_TOO_LARGE_SELECT_FEWER_FRAGMENTS')
    selected = []
    for text in texts:
        matches = []
        for message in messages:
            for part in message['parts']:
                if part.get('type') != 'text' or not isinstance(part.get('text'), str):
                    continue
                if (part['text'].count(text) != 1
                        or arguments.get('content_index', part['content_index']) != part['content_index']):
                    continue
                assembled, proof = bundle(part['text'], text, scope='fragment')
                matches.append({'message_id': str(message['message_id']),
                                'content_index': part['content_index'],
                                'sha256': hashlib.sha256(assembled.encode()).hexdigest(), 'text': assembled,
                                'bundle': proof})
        if not matches and arguments.get('_optional') is True:
            continue
        if len(matches) != 1:
            raise ValueError('CHAT_SOURCE_UNAVAILABLE_OR_AMBIGUOUS')
        if any((s['message_id'], s['content_index'], s['sha256']) ==
               (matches[0]['message_id'], matches[0]['content_index'], matches[0]['sha256']) for s in selected):
            raise ValueError('CHAT_SOURCE_OVERLAPPING_UNITS_SELECT_COMPLETE_ITEM')
        selected.append(matches[0])
    return selected


def check_source_scope(db, context):
    from types import SimpleNamespace
    if (context.context_scope != 'user' or not context.personal_context_allowed
            or str(context.workspace_owner_id) != str(context.actor_user_id)):
        raise PermissionError('CHAT_SOURCE_DENIED')
    _check_identity(SimpleNamespace(db=db), context)


async def read_saved_item(runtime, db, context, reference, *, request=None):
    from services.task_execution import content_objects as co
    from services.task_execution.content_blocks import item_view, format_contract
    from services.task_execution.content_revision import record_read
    import asyncio

    await asyncio.to_thread(check_source_scope, db, context)
    selection = co.ContentReadReference.model_validate(reference)
    target = co.ContentReference.model_validate({key: value for key, value in selection.model_dump(exclude_none=True).items()
        if key not in {'all_items', 'plan_ids', 'block_ids'}})
    runtime._content_source_request = request
    from services.task_execution.content_source import resolve, ContentSourceError
    try:
        source = await resolve(runtime, target, context=context, refresh=True)
    except ContentSourceError as error:
        if str(error) == 'CONTENT_SOURCE_SCOPE_DENIED':
            raise PermissionError('CHAT_SOURCE_DENIED') from error
        if str(error) in {'CONTENT_SOURCE_UNAVAILABLE', 'CONTENT_BASE_VERSION_CHANGED'}:
            raise ValueError('CHAT_CONTENT_VERSION_UNAVAILABLE') from error
        raise
    artifact, record, selected = co._load_record(source.state, target)
    views = [item_view(record, index) for index in range(1, len(record.document.items) + 1)]
    if selection.plan_ids:
        by_id = {item['id']: item for item in views}
        if any(key not in by_id for key in selection.plan_ids):
            raise ValueError('CONTENT_PLAN_UNAVAILABLE')
        items = [by_id[key] for key in selection.plan_ids]
    elif selection.block_ids:
        by_id = {block['id']: (item, block) for item in views for block in item['blocks']}
        shared = {block.id: block for block in record.document.shared_blocks}
        if any(key not in by_id and key not in shared for key in selection.block_ids):
            raise ValueError('CONTENT_BLOCK_UNAVAILABLE')
        items = []
        for key in selection.block_ids:
            if key in by_id:
                item, block = by_id[key]
                existing = next((row for row in items if row['id'] == item['id']), None)
                if existing is None:
                    items.append({**item, 'blocks': [block], 'partial': True})
                else:
                    existing['blocks'].append(block)
    elif selection.all_items:
        items = views
    else:
        index = next(i for i, item in enumerate(record.document.items, 1) if item is selected)
        items = [views[index - 1]]
    result = {'document_title': record.document.title, 'revision': record.revision,
        'format_contract': format_contract(record.document),
        'content_source': {**target.model_dump(mode='json', exclude_none=True), 'sha256': artifact.sha256},
        'shared_blocks': [block.model_dump() for block in record.document.shared_blocks
            if not selection.block_ids or block.id in selection.block_ids],
        'items': items, 'partial': bool(selection.block_ids)}
    if len(items) == 1:
        result['item'] = items[0]
    if len(json.dumps(result, ensure_ascii=False).encode()) > 100000:
        raise ValueError('CHAT_SOURCE_TOO_LARGE_SELECT_FEWER_FRAGMENTS')
    if request is not None:
        for item in items:
            record_read(runtime, request, artifact, record, item['item_index'],
                block_ids=[block['id'] for block in item['blocks']], partial=bool(selection.block_ids))
        if not selection.block_ids or any(key in {b.id for b in record.document.shared_blocks} for key in selection.block_ids):
            record_read(runtime, request, artifact, record, 0,
                block_ids=[b.id for b in record.document.shared_blocks if not selection.block_ids or b.id in selection.block_ids],
                partial=bool(selection.block_ids))
    return result




def _resolve_image_view(handler, request, context, reference):
    from services.task_execution.content_objects import ImageMessageReference
    from services.task_execution.image_resources import native_resolver

    check_source_scope(handler.db, context)
    locator = ImageMessageReference.model_validate(reference).model_dump(mode='json')
    native = native_resolver(handler, request, context)
    image, = native.resolve([{**locator, 'role': '查看来源'}])
    url = native.preview(image)
    if not url:
        raise ValueError('CHAT_IMAGE_VIEW_UNAVAILABLE')
    return locator, image, url


def read_image_view(handler, request, context, reference):
    locator, _, url = _resolve_image_view(handler, request, context, reference)
    return {'reference': locator, 'visually_present': True}, url


def show_image(handler, request, context, reference):
    locator, image, url = _resolve_image_view(handler, request, context, reference)
    return {'type': 'image', 'url': url, 'alt': '会话中的已有图片', 'image_presentation': 'existing_image',
            'width': image.get('width'), 'height': image.get('height'),
            'source_message_id': locator['message_id'], 'source_content_index': locator['content_index']}


def visual_budget_remaining(messages):
    from core.config import get_settings

    count = sum(
        isinstance(part, dict) and part.get('type') == 'image_url'
        for message in messages
        for part in (message['content'] if isinstance(message.get('content'), list) else ())
    )
    return max(0, get_settings().chat_context_max_images - count)


def visual_context_notice(messages):
    count = sum(isinstance(part, dict) and part.get('type') == 'image_url'
                for message in messages
                for part in (message['content'] if isinstance(message.get('content'), list) else ()))
    if not count:
        return ''
    return (f'[Current visual input]\n本次模型请求已附带{count}个图片输入。'
            '可以直接依据当前图像内容判断；追加读取的预算只限制额外图片，不表示已有图片不可见。'
            '图像分辨率低或内容不清时如实说明，不将其编造为视觉额度耗尽。')


def read_image_task_status(runtime, db, context, value):
    from services.task_execution.image_continuation import model_recovery_facts

    check_source_scope(db, context)
    task_id = str(UUID(value))
    state = runtime.task_execution_state
    if state is None or (str(state.conversation_id), str(state.org_id), str(state.actor_user_id)) != (
            str(context.conversation_id), str(context.org_id), str(context.actor_user_id)):
        raise PermissionError('CHAT_SOURCE_DENIED')
    operation = next((op for op in state.operations if op.tool_name == 'generate_image'
                      and op.receipt_ref == f'task:{task_id}'), None)
    if operation is None:
        raise ValueError('CHAT_IMAGE_STATUS_UNAVAILABLE')
    failure = next((fact for fact in model_recovery_facts(runtime) if fact['task_id'] == task_id), None)
    return {'task_id': task_id, 'status': operation.status, 'scope': 'original_operation',
            **({'failure': failure} if failure else {})}


def read_image_recipe(handler, request, context, image_task_id):
    from services.handlers.chat_image_request import REQUEST_KEY
    from services.task_execution.image_resources import native_resolver

    check_source_scope(handler.db, context)
    task_id = str(UUID(image_task_id))
    native = native_resolver(handler, request, context)
    # The task and its output message must both be in this input's fixed scope.
    native.validate_source_task(task_id)
    row = handler.db.table('tasks').select('user_id,org_id,conversation_id,request_params').eq(
        'id', task_id).single().execute().data
    if not row or (str(row['user_id']), str(row['org_id']), str(row['conversation_id'])) != (
            str(context.actor_user_id), str(context.org_id), str(context.conversation_id)):
        raise PermissionError('CHAT_SOURCE_DENIED')
    snapshot = (row.get('request_params') or {}).get(REQUEST_KEY) or {}
    prompt = snapshot.get('prompt')
    if not isinstance(prompt, str) or len(prompt.encode()) > 100000:
        raise ValueError('CHAT_IMAGE_RECIPE_UNAVAILABLE')
    original_inputs = []
    references = snapshot.get('references', [])
    if not isinstance(references, list) or len(references) > 16 or any(not isinstance(item, dict) for item in references):
        raise ValueError('CHAT_IMAGE_RECIPE_UNAVAILABLE')
    for item in references:
        try:
            native.verify([item], digest=False)
        except (OSError, TypeError, ValueError, PermissionError, KeyError):
            original_inputs.append({'role': item.get('role'), 'available': False})
            continue
        if item.get('source_message_id') is not None and type(item.get('source_content_index')) is int:
            ref = {'message_id': item['source_message_id'], 'content_index': item['source_content_index']}
        else:
            ref = {key: item[key] for key in ('message_id', 'content_index', 'asset_id', 'resource_ref', 'file_id')
                   if key in item}
            # Native snapshots may carry a derived file ID in addition to the
            # original selector. Export one identity accepted by MaterialReference.
            if 'message_id' in ref and type(ref.get('content_index')) is int:
                ref = {key: ref[key] for key in ('message_id', 'content_index')}
            else:
                ref = next(({key: ref[key]} for key in ('asset_id', 'resource_ref', 'file_id') if key in ref), {})
        original_inputs.append({'role': item.get('role'), 'available': bool(ref), 'reference': ref})
    return {'image_task_id': task_id, 'prompt': prompt, 'original_inputs': original_inputs,
            'options': {key: snapshot[key] for key in ('aspect_ratio', 'resolution', 'output_format') if key in snapshot}}


def source_text(db, task_id, context, args):
    check_source_scope(db, context)
    from types import SimpleNamespace
    parent = db.table('tasks').select('user_id,org_id,conversation_id,base_context_revision').eq(
        'id', task_id).single().execute().data
    if (not parent or str(parent['user_id']) != str(context.actor_user_id)
            or str(parent['org_id']) != str(context.org_id)
            or str(parent['conversation_id']) != str(context.conversation_id)
            or parent['base_context_revision'] is None):
        raise PermissionError('CHAT_SOURCE_DENIED')
    query = db.table('messages').select('id,role,content,context_revision,generation_params,conversation_id').eq(
        'conversation_id', context.conversation_id).eq('message_kind', 'conversation').eq(
        'status', 'completed').in_('role', ['user', 'assistant']).lte(
        'context_revision', parent['base_context_revision'])
    query = query.eq('org_id', context.org_id) if context.org_id else query.is_('org_id', 'null')
    message_id = args.get('message_id')
    if message_id is not None:
        query = query.eq('id', str(UUID(message_id)))
    rows = query.order('context_revision', desc=True).limit(8).execute().data or []
    if message_id is not None and not rows and not args.get('_for_execution'):
        # Legacy/interrupted text uses the same frozen-history proof as native image sources.
        from services.task_execution.image_resources import native_resolver
        request = SimpleNamespace(task_id=task_id, conversation_id=context.conversation_id)
        reader = native_resolver(SimpleNamespace(db=db), request, context)
        row = reader._message(str(UUID(message_id)))
        if row.get('role') not in {'user', 'assistant'}:
            raise PermissionError('CHAT_SOURCE_DENIED')
        rows = [row]
    if args.get('list_images') is True:
        from services.handlers.chat_context.image_sources import discovered_image_sources, model_image_sources
        groups = []
        remaining = 20
        for row in rows:
            if remaining <= 0:
                break
            images = discovered_image_sources(row, db, org_id=context.org_id,
                owner_id=context.workspace_owner_id, scope=context.context_scope, include_dimensions=False)
            if images:
                groups.append({'message_id': str(row['id']), 'context_revision': row.get('context_revision'),
                               'images': model_image_sources(images[:remaining])})
                remaining -= len(images)
        return {'image_groups': groups, 'limit': 20,
                'scope': 'selected_message' if message_id else 'recent_closed_messages'}
    messages, history = [], []
    from services.handlers.chat_context.image_sources import content_parts
    for row in rows:
        parts = [{'type': 'text', 'content_index': index, 'text': part['text'],
                  **({'content_artifact_id': part['content_artifact_id']} if part.get('content_artifact_id') else {})}
                 for index, part in enumerate(content_parts(row['content']))
                 if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str)
                 and not (args.get('_for_execution') and part.get('content_incomplete'))]
        messages.append({'message_id': str(row['id']), 'parts': parts})
        for part in parts:
            from services.handlers.chat_input_handoff import line_starts
            if args.get('_full') and len(part['text'].encode()) > 100000:
                raise ValueError('CHAT_INPUT_TOO_LARGE')
            item = {'message_id': str(row['id']), 'role': row['role'],
                    'context_revision': row.get('context_revision'),
                    'content_index': part['content_index'],
                    'text': part['text'] if args.get('_full') else part['text'][:20000],
                    'sha256': hashlib.sha256(part['text'].encode()).hexdigest(),
                    'line_starts': line_starts(part['text'] if args.get('_full') else part['text'][:20000])}
            if part.get('content_artifact_id'):
                item['content_artifact_id'] = part['content_artifact_id']
            if not args.get('_full') and len(part['text']) > 20000:
                item.update(requires_explicit_read=True, total_chars=len(part['text']), truncated=True)
            history.append(item)
    selected = select_text_fragments(messages, args)
    if selected:
        from services.agent.tool_result_envelope import SOURCE_SELECTION_BUDGET
        result = {'sources': selected} if 'text_exacts' in args else {'source': selected[0]}
        if len(json.dumps(result, ensure_ascii=False)) > SOURCE_SELECTION_BUDGET:
            raise ValueError('CHAT_SOURCE_TOO_LARGE_SELECT_FEWER_FRAGMENTS')
        return result
    total = 0
    for item in history:
        size = len(item['text'].encode())
        if total + size > 100000:
            item['text'] = ''
            item['requires_explicit_read'] = True
        else:
            total += size
    result = {'messages': history}
    if (message_id and not args.get('_for_execution') and history
            and all(part['role'] == 'assistant' for part in history)):
        try:
            images = message_source_images(db, task_id, context, str(UUID(message_id)))
        except (ValueError, PermissionError):
            images = ()  # Text reading remains available when image provenance is absent.
        if images:
            result['source_images'] = [{'index': index, 'name': image.name,
                'reference': image.reference.model_dump(mode='json', exclude_none=True)}
                for index, image in enumerate(images, 1)]
    return result


def _author_input(db, task_id, context, message_id):
    from types import SimpleNamespace
    from services.task_execution.image_resources import native_resolver

    native = native_resolver(SimpleNamespace(db=db), SimpleNamespace(task_id=task_id,
        conversation_id=context.conversation_id), context)
    owner = db.table('tasks').select('user_id,org_id,conversation_id,input_message_id').eq(
        'assistant_message_id', message_id).eq('type', 'chat').eq('status', 'completed').limit(2).execute().data or []
    owner = [row for row in owner if str(row['user_id']) == str(context.actor_user_id)
             and row['org_id'] == context.org_id and row['conversation_id'] == context.conversation_id]
    if len(owner) != 1 or not owner[0].get('input_message_id'):
        raise ValueError('CONTENT_MESSAGE_SOURCE_ORIGIN_UNAVAILABLE')
    original = native._message(str(owner[0]['input_message_id']))
    if original['role'] != 'user':
        raise ValueError('CONTENT_MESSAGE_SOURCE_ORIGIN_UNAVAILABLE')
    return original


def message_source_images(db, task_id, context, message_id):
    from services.task_execution.content_objects import source_images_from_message
    return source_images_from_message(_author_input(db, task_id, context, message_id))


def prepare_message_content(db, task_id, context, source, observed):
    """Copy authorized completed message ranges and their authoritative original images."""
    from services.handlers.chat_input_handoff import _range
    from services.task_execution.content_objects import ContentDocument, source_images_from_message
    from services.handlers.chat_context.image_sources import content_parts

    message_id = str(source.message_id)
    query = {'message_id': message_id, '_full': True, '_for_execution': True}
    messages = source_text(db, task_id, context, query)['messages']
    from services.task_execution.content_groups import index_document, bind_group
    parts = [m for m in messages if m['role'] == 'assistant'
             and (source.content_index is None or m['content_index'] == source.content_index)]
    if len(parts) > 1 and not source.items:
        parts = [m for m in parts if index_document(m['text'], allow_plain=True) is not None]
    if len(parts) != 1:
        raise ValueError('CONTENT_MESSAGE_SOURCE_BOUNDARIES_REQUIRED')
    part = parts[0]
    if part.get('content_artifact_id'):
        raise ValueError('CONTENT_MESSAGE_SOURCE_ALREADY_REGISTERED')
    key = f"{message_id}:{part['content_index']}"
    if (source.items or key in observed) and observed.get(key) != {k: part[k] for k in ('sha256', 'context_revision')}:
        raise ValueError('CONTENT_MESSAGE_SOURCE_UNAVAILABLE_OR_CHANGED')
    text = part['text']
    items, ranges, gaps = [], [], ()
    if source.items:
        for item in source.items:
            start, end = _range(text, {'first_line': item.first_line, 'last_line': item.last_line})
            if ranges and start < ranges[-1][1]:
                raise ValueError('CONTENT_MESSAGE_SOURCE_OVERLAP')
            ranges.append((start, end))
            items.append({'title': item.title, 'body': text[start:end]})
        document = ContentDocument.model_validate({'title': source.title, 'items': items})
    else:
        group = index_document(text, allow_plain=True)
        if group is None:
            raise ValueError('CONTENT_MESSAGE_SOURCE_BOUNDARIES_REQUIRED')
        document, ranges, gaps = group.document, group.ranges, group.gaps

    proof = {'message_id': message_id, 'content_index': part['content_index'], 'ranges': ranges,
             'sha256': part['sha256'], 'context_revision': part['context_revision']}
    origin = _author_input(db, task_id, context, message_id)
    images = source_images_from_message(origin)
    question = '\n'.join(p.get('text', '') for p in content_parts(origin['content']) if p.get('type') == 'text')
    document = bind_group(document, images, question, source.source_image_indices)
    document = document.model_copy(update={'notes': json.dumps({'message_source': proof}, ensure_ascii=False)})
    return document, images, {**proof, 'display_gaps': gaps}


def inject_source_code(code, text):
    import ast
    lines = code.splitlines(keepends=True)
    offset = 0
    try:
        body = ast.parse(code).body
    except SyntaxError:
        body = ()
    for node in body:
        if isinstance(node, ast.ImportFrom) and node.module == '__future__':
            offset = node.end_lineno
        elif offset == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            offset = node.end_lineno
        else:
            break
    lines.insert(offset, f"\nchat_source_text = {text!r}\n")
    return ''.join(lines)


def semantic_context(request, runtime=None):
    projection = request_projection(runtime, request)
    raw = projection.get('request_context')
    if raw is None:
        return None
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    return ImageRequestContext.model_validate(raw)


def references_lookup(arguments, sources, *, discovery=False):
    # Only a reference to a specific lookup output is a dependency. Search
    # terms may themselves discuss tool names or template syntax.
    values = list(arguments.values())
    while values:
        value = values.pop()
        if isinstance(value, dict):
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
        if not isinstance(value, str):
            continue
        if not discovery and '${' not in value and '{{' not in value:
            continue
        for source in sources:
            # A bare dotted string may be a filename. Only the discovery
            # receipt's own fields identify a path outside explicit references.
            root = re.escape(source)
            suffix = r'(?:\.[\w-]+|\[\d+\])*'
            field = r'\.(?:ok|status|code|message|tools(?:\[\d+\](?:\.\w+)*)?|recovery)'
            reference = root + suffix
            if discovery and re.fullmatch(root + field, value.strip()):
                return True
            # Count immediately preceding slashes in the decoded string.
            # An odd one escapes this token only. A later real reference still binds.
            expression = rf'\$\{{\s*{reference}\s*\}}|\{{\{{\s*{reference}\s*\}}\}}'
            for match in re.finditer(expression, value):
                start = match.start()
                while start and value[start - 1] == '\\':
                    start -= 1
                if (match.start() - start) % 2 == 0:
                    return True
    return False


def observation_batch(calls):
    controls = {c['name'] for c in calls} & CONTROLS
    return bool(controls and controls <= {LIST_IMAGES, READ, DISCOVER}
                and any(c['name'] not in controls for c in calls))


def dependency_rejection():
    return dict(ok=False, accepted=False, code='TOOL_INPUT_DEPENDENCY_UNAVAILABLE',
                submission_state='not_dispatched', message='本项依赖的输入或同一次确认未通过核验。')


def dependent_ids(calls, failed, *, proposal_arguments=None):
    """Trace actual input dependencies, including one decision covering several items."""
    from services.task_execution.content_objects import SAVE
    from services.task_execution.direct_loop import content_reference

    from services.tools.argument_validation import proposal_input

    blocked = set(failed)
    if not blocked or len(calls) == 1:
        return blocked
    arguments = {}
    documents = {}
    confirmations = set()
    writes = set()
    for call in calls:
        key = call['id']
        try:
            args = proposal_input(call, proposal_arguments)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(args, dict):
            continue
        arguments[key] = args
        if call['name'] == 'generate_image' and 'confirmation_proposal' in args:
            confirmations.add(key)
        if call['name'] == SAVE:
            writes.add(key)
        ref = content_reference(call['name'], args)
        if isinstance(ref, dict):
            identity = ref.get('artifact_id') or ref.get('content_ref')
            if isinstance(identity, str) and identity:
                documents.setdefault(identity, set()).add(key)

    # One confirmation is recorded atomically. A revision and a consumer of
    # that same document also cannot silently switch versions on failure.
    groups = [confirmations, *(ids for ids in documents.values() if ids & writes)]
    while True:
        previous = blocked.copy()
        for group in groups:
            if group & blocked:
                blocked.update(group)
        blocked.update({key for key, args in arguments.items()
                        if key not in blocked and references_lookup(args, blocked)})
        if blocked == previous:
            return blocked


def unaffected_reads(calls, blocked, context):
    """Keep authorized reads independent of a failed handoff or target."""
    from services.tools.catalog import build_capability_catalog
    policy = ToolPolicy(build_capability_catalog())
    blocked = dependent_ids(calls, blocked)
    reads = []
    for call in calls:
        if call['id'] in blocked or policy.registry.get(call['name']) is None:
            continue
        try:
            args = json.loads(call['arguments'])
        except (TypeError, ValueError):
            continue
        if not isinstance(args, dict):
            continue
        decision = policy.decide(call['name'], context, args)
        if decision.operation == 'read' and decision.outcome == 'allow':
            reads.append(call)
    return reads


def independent_calls(calls, arguments, provider_ids):
    # A control result can only be consumed after it exists. Independence
    # does not imply permission or parallelism. Native admission follows.
    blocked = {c['id'] for c in calls if c['name'] in CONTROLS}
    sources = blocked | set(provider_ids)
    if any(c['name'] == DISCOVER for c in calls):
        sources.add(DISCOVER)
    blocked.update(c['id'] for c in calls if references_lookup(
        arguments.get(c['id'], {}), sources, discovery=True))
    blocked = dependent_ids(calls, blocked)
    return [c for c in calls if c['id'] not in blocked]


def order_discovery_receipts(messages):
    """Also works after pending_batch restores only unanswered IDs."""
    end = len(messages)
    start = end
    while start and messages[start - 1].get('role') == 'tool':
        start -= 1
    if not start:
        return
    calls = messages[start - 1].get('tool_calls') or []
    if any(c['function']['name'] == DISCOVER for c in calls):
        order = {c['id']: i for i, c in enumerate(calls)}
        messages[start:] = sorted(messages[start:], key=lambda m: order[m['tool_call_id']])


def response_text(runtime, request, blocks, response, effects=None):
    """Project the same current evidence on a live response or an older checkpoint."""
    from services.task_execution.completion import image_effects, active_image_effects
    from services.task_execution.request_resolution import image_status_reply
    from . import existing_image_delivery

    text = response['text']
    question = response.get('purpose') == 'clarification'
    if (existing_image_delivery.action(runtime, request) == 'display_existing'
            and not existing_image_delivery.complete(runtime, request, blocks)):
        return text + '\n\n本次尚未展示图片。' if question else existing_image_delivery.MISSING
    effects = effects if effects is not None else image_effects(runtime, request)
    if active_image_effects(runtime, request, effects=(effects['effects'], effects['reused'])) is None:
        return text
    status = image_status_reply(runtime, request, effects=effects)
    return text + '\n\n' + status if question or effects['status'] != 'native_effect' else status
