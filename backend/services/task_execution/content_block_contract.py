"""One model-facing contract for the existing content save tool."""
import copy
from .content_blocks import IMAGE_BLOCK_GUIDANCE, authoring_format

LEGACY_GUIDANCE = '用户要求创作或修订可复用成果时使用本工具；普通问答直接回复。Skill和用户要求决定内容、章节顺序及Markdown格式；JSON字段只是承载位置，不是创作清单。在同一次生成中按Skill完整创作并通过save_task_text提交，不先回复再复制保存。单段无分组正文用text；多个独立方案放document.items，各方案blocks按原顺序保存全部内容。文档、方案和板块的title均可选，仅在实际有标题时填写；不为填JSON新增标题、总述或章节。text保留完整段落、列表符号、表格、代码块、空格及限制，不缩写、不省略、不写同上或引用不存在的板块。可选字段有对应内容才填写，没有则省略，不填null；Skill要求的内容不能因承载字段可选而省略。shared_blocks仅保存实际适用于整组的共同内容，展示在各方案前一次，执行每个方案时自动带上；没有共同内容则省略，不能放进第一个方案再让其他方案引用它。新建不填写ID或版本，后台分配；不填写body或display_prefix，不另存重复正文。素材仅填写在document.items[].materials，顶层没有materials；materials是数组，reference是对象，不序列化为字符串；仅在需要显式绑定真实素材时填写；省略时沿用后台已有的原图保留与选择规则，不虚构引用。options仅填写当前Schema列出的执行参数，没有需要提交的规格则省略；配色、造型、材质、印刷工艺及其他视觉要求写入text，不放options。后台已管理的参数不重填，不在text重复规定输出参数。产品实际尺寸、比例关系和构图要求完整保留在text。已有方案执行直接引用content_source，不重新抄写或保存；修订先读指定版本，base复制真实引用，updates用plan_id定位，block_ops明确replace/add/delete/move；replace提交该块完整新text。省略修改字段保留原值；清除方案或板块标题显式用clear_title=true，不同时提供title。仅改规格只提交options并保留未改规格。共享修改用shared_block_ops。只写时continue_execution=false，本轮明确写完执行才为true；保存本身不派发。confirmation仅在用户明确设置等待条件时填写tool及wait_for或wait_all，不作为批准。分批完整稿用delivery_complete，尚未结束时false，最后一次true。'

OUTPUT_GUIDANCE = (
    '提交前对照用户要求核对方案数量和每稿的执行内容。一次交付多个独立方案时，每稿单独占一个 document.items 元素。'
    '按块区分展示和执行时，只有 input 会送去执行，不能把完整提示词仅放在 display 或只把负面要求放入 input。'
    '新建图片稿时，只有用户明确指定的输出比例、像素或清晰度才按当前结构填写各稿的options。'
    '用户未指定时省略相应参数，默认值由后台确定，不自行设定2K等规格。'
    '输出规格不写入展示正文或生图提示词。产品实际尺寸、比例关系和构图要求仍写入text。'
)

GUIDANCE = (
    '用户要求创作或修订可复用成果时使用本工具；普通问答直接回复。'
    'Skill和用户要求决定内容、章节顺序及Markdown格式；JSON字段只是承载位置，不是创作清单。'
    '在同一次生成中按Skill完整创作并通过save_task_text提交，不先回复再复制保存。'
    '单段无分组正文用text。多稿用document.items逐项保存完整方案，沿用前文扩写新稿也如此。每个可单独选择的方案对应一个 item。两稿应有两个 item，不能把两稿写成同一 item 下的多个 blocks。'
    '各方案blocks保留原顺序，只有修改已保存条目才用base和updates。'
    '文档、方案和板块的title均为可选索引名称，仅供搜索定位，不用于显示或组装正文；没有则省略，不为填JSON新增内容。'
    '新建时text承载完整可见Markdown，实际副标题也写入text；方案主标题用首个普通板块的text保存，整组标题用document.shared_blocks的首个板块保存，没有标题不补。后台不从title重建标题，不依赖JSON字段顺序。'
    'text保留完整段落、列表符号、表格、代码块、空格及限制，不缩写、不省略、不写同上或引用不存在的板块。'
    '可选字段有对应内容才填写，没有则省略，不填null；Skill要求的内容不能因承载字段可选而省略。'
    'document.shared_blocks与document.items并列，均为数组，不放在顶层，不编码为字符串。共同内容放在document.shared_blocks，展示在各方案前一次；'
    '没有共同内容则省略，不能放进第一个方案再让其他方案引用它。'
    '新建不填写ID或版本，后台分配；不填写body或display_prefix，不另存重复正文。'
    '素材仅填写在document.items[].materials，顶层没有materials；materials是数组，reference是对象，不序列化为字符串；新稿沿用历史图片时逐项从当前目录复制所选图片引用，用于生成的图标为input，不能靠省略字段继承旧稿原图。'
    'options仅填写当前Schema列出的执行参数，没有需要提交的规格则省略；配色、造型、材质、印刷工艺及其他视觉要求写入text，不放options。后台已管理的参数不重填，不在text重复规定输出参数。'
    + IMAGE_BLOCK_GUIDANCE +
    '新建图片方案逐块标注purpose，只能填display或input。纯展示标题用display，标题Markdown写入text，不增加heading字段。设计拆解、替换建议和使用说明用display，每稿的完整提示词和实际图像限制用input。'
    '已有方案执行直接引用content_source；未标注用途的旧稿按当前读取或修订指引处理。修订先读指定版本并遵循回执format_contract。base复制真实引用，'
    'updates用plan_id定位，block_ops明确replace/add/delete/move；replace提交该块完整新text。'
    '省略修改字段保留原值；新格式title/clear_title只修改索引，修改可见标题须提交对应text。清除索引显式用clear_title=true，不同时提供title。'
    '仅改规格只提交options并保留未改规格。共享修改用shared_block_ops。'
    '只写时continue_execution=false，本轮明确写完执行才为true；保存本身不派发。'
    '普通选稿只用continue_execution=false停在出稿，不附加批次确认。'
    '仅当用户或已选方法明确要求审稿、批准等等待条件时，在confirmation填写tool及wait_for或wait_all，不作为批准。'
    'delivery_complete仅说明文字是否已全部提交；分批未结束时false，最后一批true。continue_execution独立说明本轮是否还要执行生图、文件等后续动作；文字写完但仍要执行时两者均为true。只写完成后无需重复解释或再保存；有后续动作则继续调用对应工具。'
)


def guidance():
    from .material_binding import GUIDANCE as MATERIAL_RULES
    return (GUIDANCE if authoring_format() else LEGACY_GUIDANCE) + OUTPUT_GUIDANCE + MATERIAL_RULES


def examples(*, execution_requested=False):
    rows = _markdown_examples() if authoring_format() else legacy_examples()
    for row in rows:
        row['delivery_complete'] = True
        row['continue_execution'] = execution_requested
    rows.append({'text': '已完成的第一部分正文。',
                 'delivery_complete': False, 'continue_execution': execution_requested})
    return rows


def _markdown_examples():
    return [
        {'document': {'items': [{'title': '桌面场景', 'blocks': [
            {'purpose': 'display', 'text': '# 桌面场景'},
            {'purpose': 'input', 'title': '画面要求', 'text': '## 画面要求\n\n- 保留真实产品结构。\n- 桌面留白，不增加道具。'},
            {'purpose': 'input', 'title': '限制', 'text': '## 限制\n\n禁止水印及变形。'}]}]}, 'continue_execution': False},
        {'text': '窗边的光慢慢落在桌面上，杯里的茶还温着。'},
        {'document': {'shared_blocks': [{'purpose': 'input', 'text': '保留产品真实材质和结构。'}],
            'items': [
                {'title': '明亮场景', 'blocks': [
                    {'purpose': 'display', 'text': '# 明亮场景'},
                    {'purpose': 'input', 'text': '产品居中，浅灰背景，柔和侧光，完整保留产品边缘。'}]},
                {'title': '暗调场景', 'blocks': [
                    {'purpose': 'display', 'text': '# 暗调场景\n\n用轮廓光突出边缘。'},
                    {'purpose': 'input', 'text': '产品置于深色桌面，侧逆光勾勒轮廓，正面柔光补光。'}]}]}}
    ]


def save_schema():
    from .content_objects import save_parameters, SAVE
    parameters = copy.deepcopy(save_parameters())
    complete = bool(authoring_format())
    definitions = parameters['$defs']
    definitions['ContentDocument']['properties'].pop('text_format', None)
    item = definitions['ContentItem']
    for name in ('id', 'body', 'display_prefix'):
        item['properties'].pop(name, None)
    item['required'] = ['blocks']
    item['properties']['blocks']['minItems'] = 1
    block = definitions['ContentBlock']
    block['properties'].pop('id', None)
    block['required'] = ['text']
    block['properties']['text']['description'] = '完整可见Markdown（新建含实际标题及正文）；title仅用于索引，后台不另拼标题。修订旧稿按读取回执的格式。保留列表、表格、空白和限制。'
    for shape in (item, block, definitions['ContentDocument']):
        title = shape['properties']['title']
        shape['properties']['title'] = {**next(v for v in title['anyOf'] if v.get('type') == 'string'),
            'description': title.get('description', '可选的实际标题，没有则省略。')}
    for shape in (item, block, definitions['ContentDocument']):
        shape['properties']['title']['description'] = (
            '可选索引名称，用于搜索定位；新格式不参与展示。可见标题写入text；旧稿修订遵循读取回执。'
            if complete else '可选实际标题，后台会拼到正文前；正文不重复添加该标题。')
    parameters['properties']['text'] = {'type': 'string', 'minLength': 1, 'maxLength': 32000, 'pattern': r'\S',
        'description': '单段完整Markdown正文，与document/base/message_source互斥；无需标题或分组时直接使用。'}
    definitions['ContentDocument']['properties']['shared_blocks']['description'] = (
        '可选：适用于整组的完整Markdown内容，展示一次。图片稿的共同执行要求标为input，说明标为display。')
    parameters['properties']['shared_block_ops']['description'] = '修改整组共用板块，影响所有方案；仅在用户选择整组时使用。'
    patch = definitions['ContentItemPatch']
    patch['properties']['title']['description'] = (
        '可选索引改名；新格式不改变可见主标题，修改显示标题须编辑对应text。旧稿遵循读取回执。')
    patch['properties']['clear_title']['description'] = (
        '显式清除索引名称，不改变新格式text中的显示标题；不与title同时提供。旧稿遵循读取回执。')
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
    operation['properties']['block_id']['description'] = (
        '替换、删除或移动时，逐条复制本次读取回执中目标 blocks[].id 或 shared_blocks[].id。'
        '这是单个板块的标识，不能用方案编号、标题或顺序代替。新增板块不填写。')
    operation['properties']['title']['description'] = (
        '板块索引名称；新格式仅用于搜索定位，不改可见标题。旧稿按读取回执的标题拼接规则。')
    operation['properties']['text']['description'] = (
        '该块完整替换Markdown；保留未要求改动的可见标题、正文、列表和限制，不只提交改动片段。')
    operation['properties']['clear_title']['description'] = (
        '清除板块索引名称，不删除新格式text中的可见标题；省略保留，不与title同时提供。')
    for key, field in operation['properties'].items():
        if key != 'before_id' and 'anyOf' in field:
            field['anyOf'] = [option for option in field['anyOf'] if option.get('type') != 'null']
            field.pop('default', None)
    branches = []
    for op, required, allowed in (
            ('replace', ['block_id'], ['block_id', 'title', 'text', 'clear_title', 'purpose']),
            ('add', ['text'], ['title', 'text', 'before_id', 'purpose']),
            ('delete', ['block_id'], ['block_id']),
            ('move', ['block_id'], ['block_id', 'before_id'])):
        branch = {'type': 'object', 'additionalProperties': False,
                  'required': ['op', *required], 'properties': {
                      'op': {'const': op}, **{key: operation['properties'][key] for key in allowed}}}
        if op == 'replace':
            branch['anyOf'] = [{'required': [key]} for key in ('title', 'text', 'clear_title', 'purpose')]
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
    parameters['properties']['updates']['description'] = '仅修改选定方案：plan_id或原item_index定位，block_ops修改板块，replace、delete、move 每条必填 block_id，来自读取结果的 blocks[].id。options和materials只在变化时提供。省略字段保留，options提供时保留未改规格。'
    parameters['examples'] = examples()
    block['properties']['purpose'] = {'type': 'string', 'enum': ['input', 'display'],
        'description': '新建可执行稿件时逐块标注。每稿至少一个 input，用于完整生成指令。display 只给用户看。填写 title 不代表已指定用途。修订旧稿省略时保留原值。'}
    parameters['x-content-profile'] = 'content-blocks-v1'
    return {'type': 'function', 'function': {'name': SAVE, 'description': guidance(), 'parameters': parameters}}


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
        if changes.get('saved_revision') or changes.get('image_prompt_boundary') or changes.get('materials'):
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


def legacy_examples():
    return [{'continue_execution': False,
      'document': {'items': [{'blocks': [{'text': '- 保留真实产品结构。\n- 桌面留白，不增加道具。', 'title': '画面要求'},
                                         {'text': '禁止水印及变形。', 'title': '限制'}],
                              'title': '桌面场景'}]}},
     {'text': '窗边的光慢慢落在桌面上，杯里的茶还温着。'},
     {'document': {'items': [{'blocks': [{'text': '柔和侧光，完整保留产品边缘。'}], 'title': '明亮场景'},
                             {'blocks': [{'text': '| 区域 | 内容 |\n| --- | --- |\n| 中部 | 产品主体 |', 'title': '版式'},
                                         {'text': '不要添加其他物品。'}],
                              'title': '安静场景'}],
                   'shared_blocks': [{'text': '- 所有版本保留真实产品材质。', 'title': '共同要求'}]}}]


def offer_reference_drafts(runtime, request, tools):
    """Narrow only a fresh single-method reference draft with one current reference and no execution."""
    from . import content_objects as co, item_confirmation
    from .image_reference_catalog import for_runtime
    from services.handlers.chat import content_tools

    from .direct_loop import active_image_methods
    from .methods import REFERENCE_PROMPTS_PROFILE

    skills = getattr(runtime, 'skill_runtime', None)
    if (not getattr(skills, 'active', None) or not authoring_format()
            or getattr(skills, 'context_version', None) == 1
            or content_tools.semantic_intent(request, runtime) not in (None, 'write')
            or content_tools.requires_continued_delivery(request, runtime)):
        return tools
    methods = active_image_methods(runtime)
    if len(methods) != 1 or next(iter(methods.values()))[0] != REFERENCE_PROMPTS_PROFILE:
        return tools
    images = co.current_source_images(request, runtime)
    directive = item_confirmation.directive(request, runtime)
    if len(images) != 1 or directive.wait_for or directive.approved or directive.tool not in (None, 'generate_image'):
        return tools
    catalog = for_runtime(runtime)
    reference = images[0].reference.model_dump(mode='json', exclude_none=True)
    handle = next((key for key, value in catalog.references.items() if value == reference), None) if catalog else None
    if not handle or (catalog.ready_image_refs is not None and handle not in catalog.ready_image_refs):
        return tools
    result = list(tools)
    for index, tool in enumerate(tools):
        fn = tool.get('function', {})
        params = fn.get('parameters', {})
        fields = params.get('properties', {})
        if (fn.get('name') != co.SAVE or params.get('x-content-profile') != 'content-blocks-v1'
                or 'document' not in fields or {'base', 'reply_text', 'message_source'} & fields.keys()
                or fn.get('_content_workflow')):
            continue
        result[index] = _reference_draft_tool(tool, handle)
    return result


def purpose_requirements(purposes):
    # The live validator supports items/not but not contains.
    return [{'not': {'items': {'properties': {'purpose': {'const': p}}}}} for p in purposes]


def _reference_draft_tool(tool, handle):
    """Keep blocks in their streaming form. Only shared input expands on decode."""
    from .content_blocks import BODY_LIMIT

    def obj(**fields):
        return {'type': 'object', 'additionalProperties': False, 'properties': fields,
                'required': list(fields)}

    def blocks(*purposes):
        block = obj(purpose={'type': 'string', 'enum': list(purposes)},
                    text={'type': 'string', 'minLength': 1, 'maxLength': BODY_LIMIT, 'pattern': r'\S'})
        schema = {'type': 'array', 'minItems': len(purposes), 'maxItems': 100, 'items': block}
        if len(purposes) > 1:
            schema['allOf'] = purpose_requirements(purposes)
        return schema

    fn = tool['function']
    item = obj(blocks=blocks('display', 'input'))
    original = fn['parameters']['$defs']['ContentItem']['properties']
    if 'options' in original:
        item['properties']['options'] = copy.deepcopy(original['options'])
    document = obj(shared_blocks=blocks('display'),
                   items={'type': 'array', 'minItems': 1, 'maxItems': 100, 'items': item})
    # Shared display text is optional, just as in ContentDocument. It cannot
    # be inserted before items once their visible prefix has been frozen.
    document['required'] = ['items']
    params = obj(shared_input=obj(image_ref={'type': 'string', 'enum': [handle]},
                                  role={'type': 'string', 'minLength': 1, 'maxLength': 200}),
                 document=document)
    description = (
        '一次调用保存本组全部参考图新稿，等待用户确认，不执行生图。原图用于全组出图时，'
        f'与 document 并列，在顶层只填一次 shared_input={{"image_ref":"{handle}","role":"商品参考图"}}，role 按实际用途填写。'
        '有公共说明时才填 document.shared_blocks，先于各稿展示；document.items 每稿一个对象，blocks 按 Skill 顺序写完整 Markdown。'
        '板块只填 purpose 和 text。标题、方案内容、视觉设定、参考图使用方式放 display；'
        '完整生图提示词与负面提示词分别放 input，text 内分别以“## 完整生图提示词”和“## 负面提示词”开头，负面要求明确写禁止事项，不使用无标题的动作清单。每稿必须兼有两种板块。可见标题直接写入 text。'
        'document.items 内不填 shared_input，每稿不重复填写素材。不在工具外重写正文，成功后不重复保存。' + OUTPUT_GUIDANCE)
    return {**tool, 'function': {**fn, 'description': description, 'parameters': params}}
