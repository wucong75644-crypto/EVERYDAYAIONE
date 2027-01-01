"""Durable argument correction for tools offered to the chat model."""

import json
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from services.task_execution.reducer import digest
from services.tools.mcp_spec import managed_binding
from services.tools.model_contracts import (
    REVIEWED_MODEL_TOOLS, decode_model_arguments, offered_argument_error,
)

KEY = 'tool_argument_repairs'
LIMIT = 3
INVALID = 'MODEL_TOOL_ARGUMENTS_INVALID'
EXHAUSTED = 'MODEL_TOOL_ARGUMENT_REPAIR_EXHAUSTED'
STOP = '已停止重试。未通过参数校验的调用没有发出，已完成的结果和已受理的任务均已保留。'
CANVAS_STOP = '本轮画布来源与已送达素材的绑定不一致，图片任务尚未提交。请重试本次操作。'
IMAGE_REPAIR_NUDGE = ('[Image argument repair] 还有图片调用未通过当前参数校验。'
                      '未通过校验的调用没有派发。'
                      '保留原文、真实图片引用和已确认规格，避免重发已受理的调用。'
                      '资料不足时请明确询问。')
IMAGE_REPAIR_STOP = '部分图片请求的参数尚未确认，相关任务未提交。已保存的成果和已受理的任务均已保留。'


def internal_image_rejection(tool_name, output):
    if tool_name != 'generate_image':
        return False
    detail = json.loads(output)
    return bool(detail.get('issues') and detail.get('code') in {INVALID, EXHAUSTED})


def image_repair_can_resume(runtime, request, messages, blocks):
    from services.handlers.chat.content_tools import selects_previous_item
    from services.task_execution.request_resolution import binding

    # A legacy request to reuse an unspecified saved prompt may need a choice
    # from the user, even if the previous tool call had a schema error.
    if selects_previous_item(request, runtime) and binding(runtime) is None:
        return False
    return unresolved_image_batch(runtime, request, messages, blocks)


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra='forbid')

    version: Literal[1] = 1
    input_id: str = Field(min_length=1, max_length=128)
    input_version: str = Field(min_length=64, max_length=64)
    counts: dict[str, StrictInt]
    stopped: bool
    reason: Literal['canvas_binding', 'service_rejection'] | None = None


def _input_id(runtime, request, previous):
    if previous and runtime.checkpoint_base.get('_continuation_input'):
        return previous.input_id
    source = getattr(getattr(request, 'context_anchor', None), 'input_message_id', None)
    return str(source or runtime.turn_id)


def _input_version(runtime, input_id):
    changes = getattr(runtime, 'task_user_changes', None)
    delivered = sorted(str(item.event_id) for item in changes.items if item.delivered) if changes else []
    return digest([input_id, delivered])


def read(runtime) -> Checkpoint | None:
    data = getattr(runtime, 'checkpoint_base', {}).get(KEY)
    return Checkpoint.model_validate(data) if data is not None else None


def current(runtime, request):
    state = read(runtime)
    changes = getattr(runtime, 'task_user_changes', None)
    if changes and any(not item.delivered for item in changes.items):
        return None
    if state and state.input_version == _input_version(runtime, _input_id(runtime, request, state)):
        return state
    return None


def _target(name, action=None):
    return digest([name, action, INVALID])


def remaining(runtime, request, name, action=None):
    """Read only this input's budget. A missing ledger is not a new allowance."""
    state = current(runtime, request)
    if state is None:
        return None
    if state.stopped:
        return 0
    charged = state.counts.get(_target(name, action))
    return None if charged is None else max(0, LIMIT - charged)


def stopped(runtime, request):
    state = current(runtime, request)
    return bool(state and state.stopped)


def stop_message(runtime):
    state=read(runtime)
    if state and state.reason == 'service_rejection':
        return '已停止纠错。外部服务已返回业务错误，原回执和已完成的结果均已保留。'
    return CANVAS_STOP if state and state.reason=='canvas_binding' else STOP


def control_failure(runtime, request, call, detail):
    """Use the same input-scoped repair ledger for invalid delivery controls."""
    previous = read(runtime)
    input_id = _input_id(runtime, request, previous)
    version = _input_version(runtime, input_id)
    counts = dict(previous.counts) if previous and previous.input_version == version else {}
    target = _target(call['name'])
    batch = Batch(Checkpoint(input_id=input_id, input_version=version, counts=counts, stopped=False),
                  {call['id']: json.dumps(detail, ensure_ascii=False)}, {call['id']: target})
    batch.finish([call])
    runtime.checkpoint_base[KEY] = batch.state.model_dump(mode='json', exclude_none=True)
    result = json.loads(batch.rejections[call['id']])
    result['stopped'] = batch.state.stopped
    if result['stopped']:
        result['message'] = '本轮收尾校验次数已用完，已保存稿件保留，交付尚未关闭。'
    return result


def _operation(args, parameters):
    # Only a declared enum can select a different operation. Unknown fields,
    # cursors, and arbitrary prose never create another correction budget.
    actions = parameters.get('properties', {}).get('action', {}).get('enum', ())
    action = args.get('action')
    return action if isinstance(action, str) and action in actions else None


# Only a current, verified selection may be corrected in the same window.
_SELECTION_RECOVERY = {
    'IMAGE_SELECTION_BATCH_INVALID': ('repair_arguments', '本批未提交。一次只提交一个整批选稿调用，不与其他工具并发。'),
    'IMAGE_SELECTION_ARGUMENTS_INVALID': ('repair_arguments',
        '本批未提交。按当前定义填写 action 和必填字段。指定稿已绑定，不传 items；仅委托选稿才提供 items。'),
    'IMAGE_SELECTION_ITEMS_INVALID': ('repair_arguments',
        '本批未提交。items 只能使用本轮候选中的整数稿号，不得为空、重复或超出张数上限。'),
}


_SELECTION_TERMINAL = {
    'IMAGE_SELECTION_OFFER_CHANGED': ('stop', '本批未提交。无法核实本轮选稿工具定义，不要沿用旧调用。'),
    'IMAGE_SELECTION_STALE': ('stop', '本批未提交。当前选稿、版本或授权已失效，核对最新状态，不得沿用旧授权。'),
}


def unavailable_feedback(code):
    action, message = _SELECTION_TERMINAL.get(code) or _SELECTION_RECOVERY.get(code) or (
        None, '本轮未提供可用的工具定义，未执行。')
    result = dict(code=code, stage='validate', submission_state='not_dispatched', message=message)
    if action:
        result['recovery'] = {'action': action}
    return result


_IMAGE_INPUT_RECOVERY = {
    **_SELECTION_RECOVERY,
    'CONTENT_BLOCK_DISPLAY_ONLY': ('repair_arguments', '所选板块只供展示。使用所选稿件和共享内容中全部且仅限 purpose=input 的板块。'),
    'CONTENT_IMAGE_PROMPT_SELECTION_INCOMPLETE': ('repair_arguments',
        '使用所选方案和共享块中全部 purpose=input 的板块。可省略 block_ids 由后台按存档组装。'),
    'CONTENT_IMAGE_MATERIAL_SELECTION_CHANGED': ('reload_source',
        '核对所选方案绑定的参考图。用户明确换图时先按要求修订素材，否则保留原图，不改稿件。'),
}


# These errors come from the host's pre-dispatch source projection.
_SOURCE_RECOVERY = {
    **_IMAGE_INPUT_RECOVERY,
    'CONTENT_MATERIAL_SELECTION_CONFLICT': ('repair_arguments',
        '素材参数与当前编辑请求不一致。对照已确认的素材及input/analysis用途修正完整materials；不重写正文，不静默省略图片。'),
    'CONTENT_IMAGE_INPUT_REQUIRED': ('reload_source',
        '当前请求需要参考图，但所选稿件未绑定执行输入。读取当前方案材料及source_images，按真实候选选择或修订materials；不重写正文，不自动改为文生图。'),
    'CONTENT_MATERIAL_ROLE_TOO_LONG': ('reload_source',
        '同图输入用途合并超过200字。读取所选稿件并精简材料role，保留原图、usage与正文。'),
    'IMAGE_CANVAS_BINDING_INVALID': ('stop', CANVAS_STOP),
    'CONTENT_REGENERATED_SOURCE_AMBIGUOUS': ('reload_source',
        '未提交。所选是重新生成前的旧稿。请读取对应新稿并核对来源，不能按标题或序号替代；无法核实时请用户引用具体方案。'),
    'CONTENT_IMAGE_REGENERATION_UNCONFIRMED': ('repair_arguments',
        'regenerate只用于按原稿再生成。修改图片时填写底图 source_message_id、source_content_index 及 edit_instruction；不重新执行旧提示词。'),
    'CHAT_INLINE_IMAGE_SELECTION_CONFLICT': (
        'repair_arguments', '编辑底图与其他素材选择冲突。本次未提交；核对用户指定图片，只保留其真实引用和 edit_instruction。'),
    'IMAGE_CANVAS_REFERENCE_REQUIRED': (
        'repair_arguments', '绑定用户已指定的编辑底图，保留风格输入；在 size_requirement.reference_index 填写执行参考图的零基索引。不要改写方案或随意改比例。'),
    'IMAGE_DIMENSIONS_UNAVAILABLE': (
        'reload_source', '重新读取已选原图的真实尺寸；仍不可用时请用户补充底图或指定比例，不凭目测猜测。'),
    'CHAT_INLINE_IMAGE_GENERATED_SOURCE_REQUIRED': (
        'reload_source', '重新读取当前会话中用户指定的成图并核对引用。仍无法确认时请用户选择底图。'),
    'CONTENT_SOURCE_REQUIRED': ('reload_source', '从当前成果目录选取来源。需要时先用会话读取工具读取原稿。'),
    'CONTENT_OBJECT_UNAVAILABLE_OR_CHANGED': ('reload_source', '重新读取当前目录，使用选定条目的当前版本。'),
    'CONTENT_BASE_VERSION_CHANGED': ('reload_source', '核对用户指定版本和当前目录，重新读取同一稿件；不自动换成最新版。'),
    'CONTENT_ITEM_UNAVAILABLE': ('reload_source', '核对当前目录的条目编号。多个候选无法区分时请用户选择。'),
    'CONTENT_SOURCE_IMAGE_SELECTION_REQUIRED': ('reload_source', '核对该条目的可选原图。用户意图明确时选择对应原图，否则请用户选择。'),
    'CONTENT_IMAGE_SELECTION_CONFLICT': ('repair_arguments', '按本轮意图只填写一种原图选择。'),
    'CHAT_TOOL_DISCOVERY_REQUIRED': ('discover_tool', '先查找本轮可用工具，下一轮按实际提供的定义调用。'),
}


def selection_rejections(calls, errors):
    return {call['id']: (error['code'], error['message']) for call in calls
            if call['name'] == 'generate_image' and (error := errors.get(call['id']))
            and error.get('code') in _SELECTION_RECOVERY}


def source_guidance(code):
    return _IMAGE_INPUT_RECOVERY[code][1] if code in _IMAGE_INPUT_RECOVERY else '本次未派发，输入核验失败：' + code


def source_rejections(calls, errors):
    return {call['id']: _SOURCE_RECOVERY[errors[call['id']][0]] for call in calls
            if call['id'] in errors and errors[call['id']][0] in _SOURCE_RECOVERY
            and call['name'] in {'generate_image', 'generate_video', 'code_execute'}
            and (call['name'] == 'generate_image' or errors[call['id']][0] not in _IMAGE_INPUT_RECOVERY)}


def checks_format(name, repair_chat_images):
    'Use the same decoder for fresh chat inputs at proposal and projection.'
    return name in REVIEWED_MODEL_TOOLS or (repair_chat_images and name == 'generate_image')


def owns(name, offer, repair_chat_images, registry=None):
    return offer.get('parameters') is not None and (
        checks_format(name, repair_chat_images) or name == 'plan_ecommerce_images'
        or (registry is not None and managed_binding(registry.get(name)) is not None)
    )


def _exhausted(detail):
    """Preserve the producing host's fields. Only the caller decides exhaustion."""
    result = dict(detail)
    if detail.get('code') not in {INVALID, EXHAUSTED}:
        result['original_code'] = detail.get('code')
    result.update(code=EXHAUSTED, recovery={'action': 'stop'}, message=STOP)
    return result


def _public_rejection(raw):
    """Read only the pre-dispatch validator's own public error envelope."""
    try:
        detail = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    if (isinstance(detail, dict) and detail.get('stage') == 'validate'
            and detail.get('submission_state') == 'not_dispatched'
            and isinstance(detail.get('code'), str)
            and (detail['code'] in (INVALID, EXHAUSTED) or detail['code'] in _SOURCE_RECOVERY)):
        return detail
    return {}


def exhausted_rejection(raw):
    """Project host validation feedback, never arbitrary tool output or arguments."""
    detail = _public_rejection(raw)
    code = detail.get('code')
    if code in _SOURCE_RECOVERY and _SOURCE_RECOVERY[code][0] == 'stop':
        return json.dumps({'code': code, 'stage': 'validate', 'submission_state': 'not_dispatched',
                           'recovery': {'action': 'stop'}, 'message': _SOURCE_RECOVERY[code][1]}, ensure_ascii=False)
    original = detail.get('original_code') if code == EXHAUSTED else code
    result = {key: detail[key] for key in ('stage', 'submission_state') if key in detail}
    result['code'] = code or EXHAUSTED
    if isinstance(original, str) and (original == INVALID or original in _SOURCE_RECOVERY):
        result['original_code'] = original
    fields = detail.get('allowed_fields')
    if isinstance(fields, list) and all(isinstance(name, str) for name in fields):
        result['allowed_fields'] = fields
    if isinstance(detail.get('issues'), list):
        public = ('path', 'reason', 'character_offset', 'utf8_byte_offset')
        result['issues'] = [{k: issue[k] for k in public if k in issue}
                            for issue in detail['issues'] if isinstance(issue, dict)]
    return json.dumps(_exhausted(result), ensure_ascii=False)


def correction(spec, result):
    from services.tools.result import ToolResult
    if (not managed_binding(spec) or not isinstance(result, ToolResult)
            or result.kind != 'agent' or not result.execution.handler_started
            or result.execution.status != 'succeeded' or result.raw.status != 'error'
            or result.raw.source != spec.name):
        return None
    detail = result.raw.metadata.get('mcp_correction')
    if isinstance(detail, dict) and spec.error_case(detail.get('code')):
        return detail
    return None


def _returned_argument_rejection(spec, call, result):
    """A completed handler can attest an input refusal before business execution."""
    from services.tools.result import ToolResult
    return (
        isinstance(result, ToolResult) and spec is not None
        and spec.name == call['name'] and spec.name in REVIEWED_MODEL_TOOLS
        and result.audit.get('tool_call_id') == call['id']
        and result.audit.get('tool_name') == spec.name
        and result.decision.outcome == 'allow'
        and result.kind == 'agent' and result.status == 'error'
        and result.execution.status == 'succeeded' and result.execution.handler_started
        and not result.execution.cancelled and result.outcome == 'not_dispatched'
        and result.recovery_code == 'TOOL_ARGUMENTS_INVALID'
        and result.error is not None and result.error.retryable is True
    )


@dataclass
class Batch:
    state: Checkpoint
    rejections: dict[str, str]
    targets: dict[str, str]

    @classmethod
    def prepare(cls, runtime, request, calls, offers, *, repair_chat_images=False, model_arguments=None, proposal=None, registry=None):
        previous = read(runtime)
        input_id = _input_id(runtime, request, previous)
        version = _input_version(runtime, input_id)
        counts = dict(previous.counts) if previous and previous.input_version == version else {}
        rejections, targets = {}, {}
        from services.task_execution import inline_image_action

        for call in calls:
            name = call['name']
            if inline_image_action.has_prepared_call(runtime, call) and inline_image_action.is_inline_call(call):
                # Restore checks the original call digest, recipe and reservation against the checkpoint.
                continue
            if not owns(name, offers.get(name, {}), repair_chat_images, registry):
                continue
            parameters = offers[name]['parameters']
            chat_image = repair_chat_images and name == 'generate_image'
            args = {}
            try:
                args = decode_model_arguments(name, call.get('arguments'), parameters, proposal=proposal, call=call)
            except ValueError as error:
                rejection = str(error)
            else:
                input_type = None
                if chat_image:
                    from services.task_execution.content_objects import ImageContentReference
                    input_type = (ImageContentReference if 'content_source' in args
                                  else inline_image_action.request_type(parameters['properties'], args))
                    reference = args.get('content_source')
                    if (model_arguments is None and isinstance(reference, dict) and 'sha256' in reference
                            and 'content_source' in parameters['properties']):
                        # Old clients may still supply a proof that is no longer
                        # advertised. Validate it and keep it for the version check.
                        fields = parameters['properties']
                        source = fields['content_source']
                        parameters = {**parameters, 'properties': {
                            **fields, 'content_source': {**source, 'properties': {
                                **source['properties'],
                                'sha256': ImageContentReference.model_json_schema()['properties']['sha256'],
                            }},
                        }}
                # Validate short references against the wire schema and pass the
                # already resolved values to the original domain input type.
                public = model_arguments is not None
                wire = model_arguments[call['id']] if public else args
                rejection = offered_argument_error(name, wire, parameters, input_type=input_type,
                                                   public=public, native_arguments=args)
            target = _target(name, _operation(args, parameters))
            if (not rejection and registry is not None and managed_binding(registry.get(name))
                    and counts.get(target, 0) >= LIMIT):
                rejection = json.dumps(dict(code=EXHAUSTED, submission_state='not_dispatched', stage='validate'))
            if rejection:
                targets[call['id']] = target
                rejections[call['id']] = rejection
        if not rejections:
            return None

        batch = cls(Checkpoint(input_id=input_id, input_version=version, counts=counts,
                               stopped=False), rejections, targets)
        batch.finish(calls)
        return batch

    @classmethod
    def with_sources(cls, runtime, request, calls, errors, existing=None):
        recoverable = source_rejections(calls, errors)
        if not recoverable:
            return existing
        # A staged plan may already have checkpointed this sample. Extend the
        # same batch rather than reading its charges back as a previous round.
        batch = existing
        if batch is None:
            previous = read(runtime)
            input_id = _input_id(runtime, request, previous)
            version = _input_version(runtime, input_id)
            counts = dict(previous.counts) if previous and previous.input_version == version else {}
            batch = cls(Checkpoint(input_id=input_id, input_version=version, counts=counts,
                                   stopped=False), {}, {})
        charged = set(batch.targets.values())
        for call in calls:
            call_id = call['id']
            if call_id not in recoverable or call_id in batch.rejections:
                continue
            code, _ = errors[call_id]
            action, guidance = recoverable[call_id]
            batch.targets[call_id] = _target(call['name'])
            batch.rejections[call_id] = json.dumps({
                'code': code, 'stage': 'validate', 'submission_state': 'not_dispatched',
                'recovery': {'action': action}, 'message': guidance,
            }, ensure_ascii=False)
        batch.finish(calls, charged=charged)
        return batch

    @classmethod
    def returned(cls, runtime, request, calls, results, registry, already):
        """Charge actual service rejections without replacing dispatched receipts."""
        if registry is None or runtime is None:
            return None
        targets = {}
        service_targets = set()
        for call, result, _, _ in results:
            spec = registry.get(call['name'])
            if correction(spec, result):
                service_targets.add(call['id'])
            elif not _returned_argument_rejection(spec, call, result):
                continue
            if result.execution.replayed or result.execution.cached:
                continue
            args = result.audit.get('args', {})
            targets[call['id']] = _target(call['name'], _operation(args, spec.schema['function']['parameters']))
        if not targets:
            return None
        previous = read(runtime)
        input_id = _input_id(runtime, request, previous)
        version = _input_version(runtime, input_id)
        counts = dict(previous.counts) if previous and previous.input_version == version else {}
        batch = cls(Checkpoint(input_id=input_id, input_version=version, counts=counts,
                               stopped=False), {}, {**already, **targets})
        batch.finish(calls, charged=set(already.values()))
        if batch.state.stopped and service_targets.intersection(targets):
            batch.state.reason = 'service_rejection'
        runtime.checkpoint_base[KEY] = batch.state.model_dump(mode='json', exclude_none=True)
        return batch

    def finish(self, calls, *, charged=frozenset()):
        # with_sources may include an already exhausted schema rejection.
        terminal = {key for key, raw in self.rejections.items()
                    if (detail := json.loads(raw)).get('code') != EXHAUSTED
                    and detail.get('recovery', {}).get('action') == 'stop'}
        # Charge once per target per sampling round, regardless of call IDs.
        counts = self.state.counts
        for target in set(self.targets.values()) - charged:
            counts[target] = min(counts.get(target, 0) + 1, LIMIT)
        exhausted = {call_id for call_id, target in self.targets.items() if counts[target] >= LIMIT}
        for call_id in (exhausted - terminal) & self.rejections.keys():
            detail = json.loads(self.rejections[call_id])
            self.rejections[call_id] = json.dumps(_exhausted(detail), ensure_ascii=False)
        self.state.stopped = len(exhausted | terminal) == len(calls)
        if terminal:
            self.state.reason='canvas_binding'

    def record(self, runtime, messages, blocks, *, internal_images=False):
        # Preserve tool-call/result pairing in the old transcript format. A
        # rollback reader also sees these calls as closed and cannot dispatch them.
        recorded = {message.get('tool_call_id') for message in messages if message.get('role') == 'tool'}
        for call_id, output in self.rejections.items():
            if call_id not in recorded:
                messages.append({'role': 'tool', 'tool_call_id': call_id, 'content': output})
        for block in blocks:
            if block.get('tool_call_id') in self.rejections:
                output = self.rejections[block['tool_call_id']]
                block.update(status='error', execution_status='not_started', output=display_rejection(output))
                if internal_images and internal_image_rejection(block.get('tool_name'), output):
                    block['internal_image_repair'] = True
        runtime.checkpoint_base[KEY] = self.state.model_dump(mode='json',exclude_none=True)


def unresolved_image_batch(runtime, request, messages, blocks):
    """Only the current input's last image batch can request another sample."""
    repair = current(runtime, request)
    if repair is None:
        return False
    for message in reversed(messages):
        if message.get('role') == 'assistant' and message.get('tool_calls'):
            names = {call['function']['name'] for call in message['tool_calls']}
            if 'generate_image' in names:
                call_ids = {call['id'] for call in message['tool_calls']}
                return any(block.get('internal_image_repair') and block.get('tool_call_id') in call_ids
                           for block in blocks)
    return False


def display_rejection(raw):
    detail = json.loads(raw)
    message = detail.get('message') or '本次没有执行，请核对工具返回。'
    issues = detail.get('issues') or []
    if issues:
        message += ' ' + '；'.join(f"{item['path']}：{item['reason']}" for item in issues[:4])
    if detail.get('allowed_fields'):
        message += ' 可用字段：' + '、'.join(detail['allowed_fields'])
    return f"{message}（{detail['code']}）"
