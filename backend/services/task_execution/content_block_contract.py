"""One model-facing contract for the existing content save tool."""
import copy

GUIDANCE = (
    '用户要求创作或修订可复用成果时使用本工具；普通问答直接回复。'
    'Skill和用户要求决定内容、章节顺序及Markdown格式；JSON字段只是承载位置，不是创作清单。'
    '在同一次生成中按Skill完整创作并通过save_task_text提交，不先回复再复制保存。'
    '单段无分组正文用text；多个独立方案放document.items，各方案blocks按原顺序保存全部内容。'
    '文档、方案和板块的title均可选，仅在实际有标题时填写；不为填JSON新增标题、总述或章节。'
    'text保留完整段落、列表符号、表格、代码块、空格及限制，不缩写、不省略、不写同上或引用不存在的板块。'
    '可选字段有对应内容才填写，没有则省略，不填null；Skill要求的内容不能因承载字段可选而省略。'
    'shared_blocks仅保存实际适用于整组的共同内容，展示在各方案前一次，执行每个方案时自动带上；'
    '没有共同内容则省略，不能放进第一个方案再让其他方案引用它。'
    '新建不填写ID或版本，后台分配；不填写body或display_prefix，不另存重复正文。'
    'materials仅在需要显式绑定真实素材时填写；省略时沿用后台已有的原图保留与选择规则，不虚构引用。'
    'options仅填写当前Schema列出的执行参数，没有需要提交的规格则省略；配色、造型、材质、印刷工艺及其他视觉要求写入text，不放options。后台已管理的参数不重填，不在text重复规定输出参数。'
    '产品实际尺寸、比例关系和构图要求完整保留在text。'
    '已有方案执行直接引用content_source，不重新抄写或保存；修订先读指定版本，base复制真实引用，'
    'updates用plan_id定位，block_ops明确replace/add/delete/move；replace提交该块完整新text。'
    '省略修改字段保留原值；清除方案或板块标题显式用clear_title=true，不同时提供title。'
    '仅改规格只提交options并保留未改规格。共享修改用shared_block_ops。'
    '只写时continue_execution=false，本轮明确写完执行才为true；保存本身不派发。'
    'confirmation仅在用户明确设置等待条件时填写tool及wait_for或wait_all，不作为批准。'
    '分批完整稿用delivery_complete，尚未结束时false，最后一次true。'
)


def examples():
    return [
        {'document': {'items': [{'title': '桌面场景', 'blocks': [
            {'title': '画面要求', 'text': '- 保留真实产品结构。\n- 桌面留白，不增加道具。'},
            {'title': '限制', 'text': '禁止水印及变形。'}]}]}, 'continue_execution': False},
        {'text': '窗边的光慢慢落在桌面上，杯里的茶还温着。'},
        {'document': {'shared_blocks': [{'title': '共同要求', 'text': '- 所有版本保留真实产品材质。'}],
            'items': [
                {'title': '明亮场景', 'blocks': [{'text': '柔和侧光，完整保留产品边缘。'}]},
                {'title': '安静场景', 'blocks': [{'title': '版式', 'text': '| 区域 | 内容 |\n| --- | --- |\n| 中部 | 产品主体 |'},
                    {'text': '不要添加其他物品。'}]}]}}
    ]


def save_schema():
    from .content_objects import save_parameters, SAVE
    parameters = copy.deepcopy(save_parameters())
    definitions = parameters['$defs']
    item = definitions['ContentItem']
    for name in ('id', 'body', 'display_prefix'):
        item['properties'].pop(name, None)
    item['required'] = ['blocks']
    item['properties']['blocks']['minItems'] = 1
    block = definitions['ContentBlock']
    block['properties'].pop('id', None)
    block['required'] = ['text']
    block['properties']['text']['description'] = '完整Markdown正文；保留段落、列表符号、表格和限制，不因JSON格式合并或缩写。'
    for shape in (item, block, definitions['ContentDocument']):
        title = shape['properties']['title']
        shape['properties']['title'] = {**next(v for v in title['anyOf'] if v.get('type') == 'string'),
            'description': title.get('description', '可选的实际标题，没有则省略。')}
    parameters['properties']['text'] = {'type': 'string', 'minLength': 1, 'maxLength': 32000, 'pattern': r'\S',
        'description': '单段完整Markdown正文，与document/base/message_source互斥；无需标题或分组时直接使用。'}
    definitions['ContentDocument']['properties']['shared_blocks']['description'] = (
        '可选：实际适用于整组的共同内容；展示一次，执行每个方案时自动带上。没有则省略，不放进第一个方案。')
    parameters['properties']['shared_block_ops']['description'] = '修改整组共用板块，影响所有方案；仅在用户选择整组时使用。'
    patch = definitions['ContentItemPatch']
    for name in ('body', 'display_prefix', 'reference_sections'):
        patch['properties'].pop(name, None)
    document = parameters['properties']['document']
    document['properties'].pop('display_prefix', None)
    document['properties'].pop('notes', None)
    document['properties']['version'] = {'type': 'integer', 'const': 3}
    parameters['oneOf'] = [{'required': ['text']}, {'required': ['document']}, {'required': ['base']}, {'required': ['message_source']}]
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
            ('replace', ['block_id'], ['block_id', 'title', 'text', 'clear_title']),
            ('add', ['text'], ['title', 'text', 'before_id']),
            ('delete', ['block_id'], ['block_id']),
            ('move', ['block_id'], ['block_id', 'before_id'])):
        branch = {'type': 'object', 'additionalProperties': False,
                  'required': ['op', *required], 'properties': {
                      'op': {'const': op}, **{key: operation['properties'][key] for key in allowed}}}
        if op == 'replace':
            branch['anyOf'] = [{'required': ['title']}, {'required': ['text']}, {'required': ['clear_title']}]
            branch['not'] = {'required': ['title', 'clear_title']}
        branches.append(branch)
    definitions['BlockOperation'] = {'oneOf': branches}
    patch['not'] = {'required': ['title', 'clear_title']}
    from services.handlers.image_size_requirements import image_draft_options_schema
    options = image_draft_options_schema()
    options['description'] = ('可选的执行工具参数，仅填写当前结构允许且实际需要提交的字段；'
        '产品配色、结构、印刷工艺、主题与其他视觉内容放text。没有明确规格时省略，不为填参数编造内容。')
    for shape in (item, patch):
        shape['properties']['options'] = copy.deepcopy(options)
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
