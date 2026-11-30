"""One model-facing contract for the existing content save tool."""
import copy

GUIDANCE = (
    '用户要求创作或修订可复用成果时使用本工具；普通问答直接回复。'
    '按当前Skill和用户要求，在同一次生成中创作完整成果，通过save_task_text提交，不先回复再复制保存。'
    '多个独立方案分别放document.items，每项title命名方案，blocks按原顺序保存该方案全部内容。'
    '每块title和text保留Skill要求的完整章节、段落、表格和限制，不缩写、不省略、不写同上。'
    '板块名称与数量自由，不按固定模板；整组共同要求放shared_blocks，后台执行每个方案时自动带上。'
    '新建不填写ID或版本，后台分配；不填写body或display_prefix，不另存一份重复正文。'
    'materials绑定真实素材，options仅填写已确定的输出比例、清晰度等工具规格，不在text重复输出参数。产品实际尺寸、比例关系和构图要求完整保留在text。'
    '读取可以选择方案或板块，读取局部不代表可以单独生图。执行已有方案直接引用content_source，'
    '不重新抄写或保存。修订先读指定版本，base复制真实引用，updates用plan_id定位方案，'
    'block_ops明确replace/add/delete/move；replace提交该块完整新text，其他块保留。'
    '仅改规格只提交options，省略字段保留原值，不能用null清空。共享修改用shared_block_ops。'
    '只写时continue_execution=false，本轮明确写完执行才为true；保存本身不派发。'
    'confirmation用tool及wait_for或wait_all只登记用户明确设置的等待条件，不作为批准。'
    '分批完整稿用delivery_complete，尚未结束时false，最后一次true。'
)


def examples():
    return [{'document': {'title': '成果方案', 'items': [
        {'title': '方案一', 'blocks': [{'title': '内容', 'text': '按当前Skill要求填写本方案的完整内容及全部限制。'}]}]},
        'continue_execution': False}]


def save_schema():
    from .content_objects import save_parameters, SAVE
    parameters = copy.deepcopy(save_parameters())
    definitions = parameters['$defs']
    item = definitions['ContentItem']
    for name in ('id', 'body', 'display_prefix'):
        item['properties'].pop(name, None)
    item['required'] = ['title', 'blocks']
    item['properties']['blocks']['minItems'] = 1
    block = definitions['ContentBlock']
    block['properties'].pop('id', None)
    block['required'] = ['title', 'text']
    parameters['properties']['shared_block_ops']['description'] = '修改整组共用板块，影响所有方案；仅在用户选择整组时使用。'
    patch = definitions['ContentItemPatch']
    for name in ('body', 'display_prefix', 'reference_sections'):
        patch['properties'].pop(name, None)
    document = parameters['properties']['document']
    document['properties'].pop('display_prefix', None)
    document['properties'].pop('notes', None)
    document['properties']['version'] = {'type': 'integer', 'const': 3}
    parameters['oneOf'] = [{'required': ['document']}, {'required': ['base']}, {'required': ['message_source']}]
    parameters['allOf'] = [rule for rule in parameters['allOf']
        if rule.get('if', {}).get('required') != ['base']]
    parameters['allOf'].append({'if': {'required': ['base']}, 'then': {
        'anyOf': [{'required': ['updates'], 'properties': {'updates': {'minItems': 1}}},
                  {'required': ['shared_block_ops']}]}})
    shared = parameters['properties']['shared_block_ops']
    shared.pop('default', None)
    shared['anyOf'] = [option for option in shared['anyOf'] if option.get('type') != 'null']
    parameters['allOf'].extend([
        {'if': {'required': ['shared_block_ops']}, 'then': {'required': ['base']}},
        {'if': {'required': ['updates'], 'properties': {'updates': {'minItems': 1}}},
         'then': {'required': ['base']}},
    ])
    operation = definitions['BlockOperation']
    for key, field in operation['properties'].items():
        if key != 'before_id' and 'anyOf' in field:
            field['anyOf'] = [option for option in field['anyOf'] if option.get('type') != 'null']
            field.pop('default', None)
    branches = []
    for op, required, allowed in (
            ('replace', ['block_id'], ['block_id', 'title', 'text']),
            ('add', ['title', 'text'], ['title', 'text', 'before_id']),
            ('delete', ['block_id'], ['block_id']),
            ('move', ['block_id'], ['block_id', 'before_id'])):
        branch = {'type': 'object', 'additionalProperties': False,
                  'required': ['op', *required], 'properties': {
                      'op': {'const': op}, **{key: operation['properties'][key] for key in allowed}}}
        if op == 'replace':
            branch['anyOf'] = [{'required': ['title']}, {'required': ['text']}]
        branches.append(branch)
    definitions['BlockOperation'] = {'oneOf': branches}
    parameters['properties']['updates']['description'] = '仅修改选定方案：plan_id或原item_index定位，block_ops修改板块，options和materials只在变化时提供。省略字段保留，options提供时保留未改规格。'
    parameters['examples'] = examples()
    parameters['x-content-profile'] = 'content-blocks-v1'
    return {'type': 'function', 'function': {'name': SAVE, 'description': GUIDANCE, 'parameters': parameters}}


def workflow_examples(state):
    result = []
    for row in state.get('items', ()):
        changes = row.get('required_changes', {})
        patch = {'item_index': row['content_source']['item_index']}
        if any(key in changes for key in ('aspect_ratio', 'resolution', 'orientation')):
            options = dict(row.get('saved_options', {}))
            options.update({key: value for key, value in changes.items() if key in ('aspect_ratio', 'resolution')})
            if 'orientation' in changes:
                continue  # No fabricated ratio or unknown block identity in examples.
            patch['options'] = options
        if changes.get('saved_revision') or changes.get('materials'):
            continue  # Reads provide real IDs and materials; never invent them.
        if len(patch) > 1:
            result.append({'base': row['content_source'], 'updates': [patch],
                           'continue_execution': state.get('continue_execution', False)})
    return result


def revision_examples():
    return [{'base': {'artifact_id': 'content-example', 'item_index': 1},
             'updates': [{'item_index': 1, 'item': {'block_ops': [
                 {'op': 'replace', 'block_id': 'b_example_from_read', 'text': '基于真实读取内容填写该板块的完整修订正文，其余板块保留。'}]}}],
             'continue_execution': False}]
