"""Final model contracts: examples and prose describe only the offered form."""
import copy
import json

from services.tools.argument_validation import _issues, _local_schema_reference


class PublishedFunction(dict):
    """In-memory type boundary; serializes as the ordinary tool JSON, no wire flag."""


def _node(parameters, node):
    if '$ref' in node:
        return _node(parameters, _local_schema_reference(parameters, node['$ref']))
    if 'anyOf' in node:
        return _node(parameters, next((branch for branch in node['anyOf'] if branch.get('type') != 'null'), {}))
    return node


def publish(function, *, workflow=None, chat_contract=None):
    if isinstance(function, PublishedFunction):
        return copy.deepcopy(function)
    function = copy.deepcopy(function)
    parameters = function.get('parameters', {})
    fields = parameters.get('properties', {})
    sources = function.pop('_source_candidates', None)
    if function.get('name') == 'save_task_text':
        examples = parameters.setdefault('examples', [])
        if not examples and 'document' in fields:
            from .content_objects import creation_examples
            example = {key: value for key, value in creation_examples(False)[0].items() if key in fields}
            if not _issues(example, parameters, image_hints=False):
                examples.append(example)
        for example in examples:
            if _issues(example, parameters, image_hints=False):
                raise ValueError('MODEL_TOOL_EXAMPLE_CONTRACT_MISMATCH')
        guide = ['交付用户要求的完整稿件；保存不派发图片，也不增加执行批准。']
        if 'document' in fields:
            guide.append('普通新写方案直接回复编号标题和完整正文，由后台登记，无需重复调用保存。'
                         '需要各条独立素材、规格或本次提供的等待条件时，用document一次交付整组，保留原文和限制。')
        if 'base' in fields:
            guide.append('修改旧稿必须先读取本次选定版本，复制读取回执作为base，updates只列选定条目。'
                         '不另建一组代替修订；不改素材省略materials。options若提供会整体替换，复制旧值后仅改用户要求。')
        if 'message_source' in fields:
            guide.append('message_source只恢复已读取但未登记的历史原文；复制真实消息和完整行范围，不重写原稿。')
        if 'new_content' in fields:
            guide.append('new_content仅用于新的执行稿，必须与continue_execution=true及document配合；普通写稿省略。')
        if 'continue_execution' in fields:
            guide.append('只交付文字continue_execution=false；本次明确要求执行才为true，随后仍须调用执行工具。')
        if 'confirmation' in fields:
            guide.append('本次新增后续等待用confirmation对象的tool及wait_for或wait_all；不能把等待变成批准。')
        if 'delivery_complete' in fields:
            guide.append('分段交付前几次delivery_complete=false，最后一次才true；后台核验本次要求是否交齐，成功保存不等于完成。')
        if 'show_content' in fields:
            guide.append('要求执行且还要展示完整文字时show_content=true。')
        doc = _node(parameters, fields.get('document', {}))
        items = _node(parameters, doc.get('properties', {}).get('items', {}).get('items', {}))
        update = _node(parameters, fields.get('updates', {}).get('items', {}))
        item_fields = items.get('properties', {}) or update.get('properties', {})
        if 'prompt' in item_fields:
            from .reference_prompt_format import RENDERED_LIMITS
            if 'document' in fields:
                guide.append('document.reference_analysis写完整参考图判断；每项title为标题。')
            guide.append('条目prompt包含positive与negative，presentation包含scheme_content、visual_settings、reference_usage。'
                         '新稿写全章节；旧稿仅提交改变章节的完整正文，省略章节由已读取原稿保留。固定Markdown标题由后台生成。'
                         f'渲染后总长度限制：prompt={RENDERED_LIMITS["prompt"]}，presentation={RENDERED_LIMITS["presentation"]}，reference_analysis={RENDERED_LIMITS["reference_analysis"]}。')
        else:
            guide.append('每条title写标题，body写完整正文，展示说明放display_prefix；不改写成摘要或占位承诺。')
        if 'updates' in fields:
            guide.append('updates每项的修改字段直接与item_index并列，不使用item包装；原编号不变。')
        guide.append('素材每项只填写reference、role、usage，图片引用按当前目录选择，文件引用沿用已核实来源。')
        if workflow:
            from .reference_prompt_format import workflow_guidance
            guide.append(workflow_guidance(workflow))
        if sources:
            guide.append(' 本轮上传图的可选 materials[].reference（仅按用户意图选择）：' + json.dumps(sources, ensure_ascii=False))
        guide.append('本次允许的根字段：' + '、'.join(fields) + '。以下完整JSON只说明结构，引用及正文须按实际要求填写：'
                     + json.dumps(examples, ensure_ascii=False))
        function['description'] = ''.join(guide)
    if function.get('name') in {'save_task_text', 'resolve_request_target', 'read_conversation_text',
            'generate_image', 'generate_video', 'respond_without_execution'}:
        for example in parameters.get('examples', ()):
            if _issues(example, parameters, image_hints=False):
                raise ValueError('MODEL_TOOL_EXAMPLE_CONTRACT_MISMATCH')
    if chat_contract is not None:
        function = chat_contract.finalize(function)
    return PublishedFunction(function)
