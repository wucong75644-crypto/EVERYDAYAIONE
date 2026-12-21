"""One resource/action contract for model schemas, tool offers and admission.

Only structured resource kinds are inspected. User text, titles and image
captions are never used to route actions or infer execution permission.
"""
import copy
import json

from .contracts import TaskError

CODE = 'REQUEST_TARGET_ACTION_MISMATCH'
CONTENT_INTENTS = ('write', 'write_then_submit_images', 'execute_saved', 'repeat', 'explain', 'other')
GUIDANCE = (
    '动作和目标必须一致：target.kind=content表示已保存稿件，不是实际图片；'
    '操作已保存稿件时request_context.content_change必填：none原样使用，options只改输出规格，body修改内容（可同时改规格）；读取不授予执行或改写权限。'
    '只修改该稿文字/规格用write，修改后出图或按稿出图用execute_saved，明确重做同稿用repeat。'
    '按对话语义找对象。说序号、实际方案名称或“排在最前面的设计”，都应从当前指向的已保存组复制真实item_index（从1开始）。'
    '“第一套不错，先把文案写细点”选同一条但只修改；“就做那个”且没有唯一明确对象时，选择ambiguous并问清楚。'
    '目标仍是content时不能改成edit或generate，也不能为了通过校验改为current另建稿。'
    'edit用于修改实际图片（target.kind=image，或明确包含目标图片的需求）；generate用于新制作。'
    '引用实际图片写新方案仍是write或write_then_submit_images，不因为有图片就改成edit。'
    '保存稿改规格后出图，先read_conversation_text读取原条目，再save_task_text用base+updates保存，'
    '最后generate_image提交新回执的content_source；实际图片编辑才用image_ref+edit_instruction。'
    '普通ready稿件直接执行不填写media.approved，也不新增等待条件；等待条目以真实稿件目录为准。'
    '修订稿件新增后续等待必须在save_task_text.confirmation明确表达，执行批准不能当作等待条件。'
    '当前动作及目标已正确时不用重复纠正；本工具不产生出图批准或取消等待条件。'
)


IMAGE_EXECUTION_INTENTS = frozenset({'write_then_submit_images', 'execute_saved', 'generate', 'edit', 'repeat'})
IMAGE_EXECUTION_GUIDANCE = (
    'image_execution 表示本轮用户是否要求实际提交新的图片任务。结合用户完整原话及其明确指向的'
    '已保存确认项判断，不能按关键词、片段判断，也不能从附件、Skill、历史生图和提示词用途推导。'
    '「写一个生图提示词」「重新写一个方案」「先改方案，不要生成」是 not_requested；'
    '「写好方案，再用它出一张」「按第二条出一张」是 requested。'
    '否定、转述他人指令、讨论未来可能出图都不是 requested。确实无法判断时用 unclear。'
)
IMAGE_EXECUTION_SCHEMA = {'type': 'string', 'enum': ['requested', 'not_requested', 'unclear'],
                          'description': IMAGE_EXECUTION_GUIDANCE}


def resolve_intent(intent, image_execution, *, previous=None, legacy=False):
    """Keep the action and the model's current-turn execution decision consistent."""
    if intent not in IMAGE_EXECUTION_INTENTS:
        return intent
    if previous in IMAGE_EXECUTION_INTENTS and image_execution is None:
        return intent if intent == previous else None
    if previous not in {None, 'other', *IMAGE_EXECUTION_INTENTS}:
        return previous if intent == 'write_then_submit_images' else None
    if image_execution == 'requested' or (legacy and image_execution is None):
        return intent
    if intent == 'write_then_submit_images' and image_execution in {None, 'not_requested'}:
        return 'write'
    return None


def without_image_dispatch(frame):
    """Keep future wait conditions and unrelated deliveries on a draft-only turn."""
    if not isinstance(frame, dict) or not isinstance(frame.get('media'), dict):
        return frame
    media = frame['media']
    if media.get('tool') not in {None, 'generate_image'}:
        return frame
    safe = {key: media[key] for key in ('tool', 'wait_for', 'wait_all') if key in media}
    if not (safe.get('wait_for') or safe.get('wait_all')):
        safe = {}
    return {**frame, 'media': safe}


def validate(intent, target_kind):
    if target_kind == 'content' and intent in {'edit', 'generate'}:
        raise TaskError(CODE)


def schema_rules():
    saved_target = {'required': ['target'], 'properties': {
        'target': {'type': 'object', 'required': ['kind'],
                   'properties': {'kind': {'const': 'content'}}}}}
    return [
        {'if': {'required': ['request_context'], 'properties': {'request_context': saved_target}},
         'then': {'properties': {'request_context': {'required': ['content_change'],
            'properties': {'content_change': {'enum': ['none', 'options', 'body']}}}}}},
        {'not': {'required': ['intent', 'request_context'], 'properties': {
            'intent': {'enum': ['edit', 'generate']}, 'request_context': saved_target}}},
    ]


def uses_saved_protocol(intent, target_kind):
    # A stale contradictory action must never hide content_source. Admission
    # rejects the action; the resource still owns the advertised input form.
    return (intent in {'execute_saved', 'repeat'}
            or target_kind == 'content' and intent not in {'write', 'explain', 'other'})


def selection_examples():
    frame = {'content_change': 'options', 'focus': 'selected_target', 'target': {'kind': 'content', 'basis': 'explicit_reference',
        'artifact_id': 'content-example', 'revision': 1, 'item_indices': [3],
        'source_message_id': '00000000-0000-4000-8000-000000000001'},
        'size_rules': [{'scope': 'items', 'item_indices': [3], 'size': {'aspect_ratio': '1:1', 'resolution': '1K'}}]}
    return [{'intent': intent, 'request_context': copy.deepcopy(frame)} for intent in ('write', 'execute_saved')]


SELECTION_GUIDANCE = (GUIDANCE
    + ' 以下完整JSON分别表示“第三个只改为正方形1K，先不出图”和“第三个改为正方形1K并出图”：'
    + json.dumps(selection_examples(), ensure_ascii=False)
    + '。示例身份仅用于说明结构，须从真实saved_groups复制artifact_id、revision、item_indices和来源消息ID；'
      '原稿已有素材保留，不把其上传原图当作已生成的结果图。')


# Extracted only on the authenticated user-input path, never on target repair.
ACTION_LIMIT_SCHEMA = {
    'type': ['string', 'null'], 'enum': ['explain', 'read', 'partial_read', 'resume', None],
    'description': ('当前用户消息的明确动作边界。explain 仅说明或等待，read 允许读取但不生成，'
                    'partial_read 只允许局部读取，resume 明确解除原目标等待。未限定、引用和否定为 null。'),
}
