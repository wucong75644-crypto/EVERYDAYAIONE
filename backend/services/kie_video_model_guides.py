"""Read-only, per-model MCP recipes. Examples are tool inputs, never paid jobs."""
from copy import deepcopy

from services.kie_video_models import CATALOG, public_catalog
from services.kie_video_tutorials import detailed_example, tutorial


FIRST = 'https://example.com/REPLACE_WITH_UPLOADED_FIRST_IMAGE.jpg'
LAST = 'https://example.com/REPLACE_WITH_UPLOADED_LAST_IMAGE.jpg'
MIDDLE = 'https://example.com/REPLACE_WITH_UPLOADED_MIDDLE_IMAGE.jpg'
VIDEO = 'https://example.com/REPLACE_WITH_PUBLIC_REFERENCE_VIDEO.mp4'
AUDIO = 'https://example.com/REPLACE_WITH_PUBLIC_REFERENCE_AUDIO.wav'
REQUEST_KEY = 'REPLACE_WITH_NEW_REQUEST_KEY'

_SCENARIOS = {
    'kling26': ['5或10秒的单镜头短片', '单张商品图产生轻微动态；文生接口用于没有参考图的构思'],
    'kling30': ['3–15秒的商品展示', '用首尾帧约束动作起点和终点', '明确需要1080p或4K的单镜头输出'],
    'wan3': ['2–30秒连续场景', '首尾帧商品演示', '图片、动作视频、音频共同参考的创作'],
    'wanflash': ['单张商品图转5/10/15秒短片', '以720p先验证镜头、动作和产品保真度'],
    'kling4ref': ['使用多张商品/场景图作参考', '参考已有视频的动作与镜头', '没有图片时的文生视频'],
    'kling4key': ['从给定商品首帧生成连续镜头', '没有首帧时的文生视频'],
    'happywan': ['2–45秒的连续场景', '多素材参考生成', '在已有视频上编辑内容或追加新片段'],
}


def _media_steps(arguments):
    """Explain how each sample URL is replaced; only local images use our uploader."""
    images = []
    for field in ('image_url', 'end_image_url', 'keyframe_urls', 'reference_image_urls'):
        values = arguments.get(field)
        if not values:
            continue
        for index, sample in enumerate(values if isinstance(values, list) else [values]):
            target = f'{field}[{index}]' if isinstance(values, list) else field
            images.append({
                'tool': 'upload_local_image',
                'arguments': {'local_path': f'$USER_SELECTED_IMAGE_{len(images)+1}_ABSOLUTE_PATH'},
                'use_result': 'url', 'replace_create_argument': target, 'sample_url_to_replace': sample,
                'guidance': '使用客户端实际提供的本地附件路径；将成功上传返回的url填入指定参数。上传失败即停止。',
            })
    external = []
    for field in ('reference_video_urls', 'reference_audio_urls'):
        for index, sample in enumerate(arguments.get(field) or []):
            external.append({'parameter': f'{field}[{index}]', 'sample_url_to_replace': sample,
                             'guidance': '替换为真实可公开访问的HTTPS视频/音频URL；当前upload_local_image不能上传视频或音频。'})
    return images, external


def _example(model, case_id, scenario, **overrides):
    c = CATALOG[model]
    args = {'request_key': REQUEST_KEY, 'model': model,
            'prompt': '一个连续的商品展示镜头，镜头缓慢推近，保持商品外形、颜色及原有文字，不添加人物或字幕。',
            'duration_seconds': 5, 'aspect_ratio': '16:9',
            'sound': c['audio'] == 'native_requires_opt_in'}
    if c.get('default_resolution'):
        args['resolution'] = c['default_resolution']
    args.update(overrides)
    uploads, external = _media_steps(args)
    preconditions = ['这是示例模板，不能原样执行。先替换request_key及所有素材URL/本地路径。']
    if args['sound']:
        preconditions.append('本例有声：必须先有用户需要/接受声音的依据，不得为了照抄示例自动开启声音。')
    if args.get('reference_video_urls'):
        preconditions.append('参考视频输入时长也计费；提交前核对输入时长和该模型的总时长约束。')
    if args.get('reference_task_type') == 'edit':
        preconditions.append('编辑使用-1按实际输出时长计费；不能把它当成固定5秒报价，也不能假定与源视频完全等长。')
    if args.get('dynamic_range') == 'hdr':
        preconditions.append('HDR有额外费用，输出HEVC/HLG；先确认播放链支持该格式。')
    return {
        'id': case_id, 'scenario': scenario, 'preconditions': preconditions,
        'discover': [
            {'tool': 'list_video_models', 'arguments': {}},
            {'tool': 'get_video_model_guide', 'arguments': {'model': model}},
        ],
        'prepare_local_images': uploads, 'prepare_public_media': external,
        'create_video': {'tool': 'create_video', 'arguments': args},
        'follow_up': [
            {'tool': 'wait_video_task', 'arguments': {'task_id': '$CREATE_RESULT_TASK_ID', 'wait_seconds': 40},
             'repeat_while': 'continue_waiting=true且没有持续查询故障',
             'on_timeout': '继续等待同一个ID；超时不等于生成失败，不重新创建。',
             'on_fail': '仅state=fail才是最终失败：报告failure和recovery.stop_reason并停止；retry_wait是后台恢复中，继续等同一ID。费用未知不自动重试，不换模型，不由客户端重建。'},
            {'tool': 'show_video', 'arguments': {'task_id': '$CREATE_RESULT_TASK_ID'},
             'when': 'create_video在支持MCP Apps的客户端自动显示占位并跟进结果，不需要再调用展示。show_video仅用于用户主动重新查看、跨设备恢复，或客户端需单独展示工具时；助手主动完成必要展示，不等用户再次要求。',
             'fallback': '客户端不显示MCP Apps时，提供返回的视频普通链接，不把MP4作为Markdown图片。'},
        ],
    }


def model_guide(model):
    if model not in CATALOG:
        raise ValueError('Unsupported model; call list_video_models')
    c = CATALOG[model]
    family = c['family']
    capabilities = next(item for item in public_catalog() if item['model'] == model)
    examples = []

    def add(case_id, scenario, **options):
        examples.append(_example(model, case_id, scenario, **options))

    if c['image'] == 'required':
        add('first-frame', '用户上传一张商品图，生成5秒静音商品动态', image_url=FIRST)
    else:
        add('text', '只有文字要求时生成一个连续镜头')
        if c['image'] == 'optional':
            add('first-frame', '用户上传一张图片作为视频起始画面', image_url=FIRST,
                prompt='从输入首帧出发，镜头轻微推近，保持商品外形、颜色、文字及构图，不增加其他物品。')
    if c.get('end_frame'):
        add('first-last', '用两张图片约束动作的起点和终点', image_url=FIRST, end_image_url=LAST,
            prompt='从首帧平稳过渡到尾帧，保持同一商品与背景，连续动作，不切镜。')
    if c.get('keyframes'):
        add('middle-frames-hdr', '标准版Kling 4.0：首帧→中间展示动作→尾帧，1080p HDR',
            image_url=FIRST, keyframe_urls=[MIDDLE], end_image_url=LAST, duration_seconds=10,
            resolution='1080p', dynamic_range='hdr',
            prompt='从@first_frame开始，平稳经过@keyframe_1的商品展示动作，最后到达@last_frame，保持产品一致。')
    if c.get('reference_images'):
        add('image-references', '将多张商品/场景图片作为参考素材，保持数组顺序',
            reference_image_urls=[FIRST, LAST],
            prompt=('@image_1中的商品置于@image_2的场景中，镜头缓慢推近，保持商品细节。'
                    if family == 'kling4ref' else '参考Image1的商品与Image2的背景，连续缓慢推近，保持产品细节。'))
    if c.get('reference_videos'):
        options = {'reference_image_urls': [FIRST], 'reference_video_urls': [VIDEO],
                   'prompt': ('保持@image_1的商品，参考@video_1的镜头运动，形成一个连续商品展示镜头。'
                              if family == 'kling4ref' else '保持Image1的商品外观，参考Video1的镜头运动，生成连续展示镜头。')}
        if c.get('reference_audios'):
            options.update(reference_audio_urls=[AUDIO], sound=True,
                           prompt='保持Image1商品外观，参考Video1的镜头运动和Audio1的节奏，生成同步有声展示。')
        add('multimodal-references', '以真实图片和视频作参考；支持音频的模型同时演示有声参考', **options)
    if c.get('end_frame_only'):
        add('last-frame', '只指定最终画面，由模型生成到达该画面的过程', end_image_url=LAST)
    if family == 'happywan':
        add('edit', '编辑已有视频的背景并保留商品', reference_video_urls=[VIDEO],
            reference_task_type='edit', aspect_ratio='adaptive', duration_seconds=-1,
            prompt='将Video1的背景改为温暖明亮的客厅，保留商品本体、动作和已有文字，不增加人物。')
        add('extend', '在已有视频后追加5秒连续动作', reference_video_urls=[VIDEO],
            reference_task_type='extend', aspect_ratio='adaptive', duration_seconds=5,
            prompt='接着Video1最后的镜头继续缓慢推近商品，保持原有场景、商品位置和光线。')
    if c['audio'] == 'optional':
        options = {'sound': True, 'prompt': '一个连续商品展示镜头，保持产品外观，背景为轻柔环境声，无对白或音乐。'}
        if c['image'] == 'required':
            options['image_url'] = FIRST
        add('requested-audio', '用户明确要求声音时的调用；不是默认静音示例', **options)

    supported = ['request_key', 'model', 'prompt', 'duration_seconds', 'aspect_ratio', 'sound', 'reference_video_metadata', 'max_estimated_credits']
    unsupported = []
    for field, enabled in (
        ('image_url', c['image'] != 'none'), ('end_image_url', c.get('end_frame')),
        ('keyframe_urls', c.get('keyframes')), ('resolution', c['resolutions']),
        ('dynamic_range', c.get('hdr')), ('reference_task_type', c.get('reference_task_types')),
        ('reference_image_urls', c.get('reference_images')), ('reference_video_urls', c.get('reference_videos')),
        ('reference_audio_urls', c.get('reference_audios')),
    ):
        (supported if enabled else unsupported).append(field)
    scenes = list(_SCENARIOS[family])
    differences = []
    if family == 'kling26':
        scenes = ([scenes[0], '有商品照片时固定使用图生接口'] if c['image'] == 'required'
                  else [scenes[0], '没有参考图片时使用文字描述；有图改选图生接口'])
    if family == 'kling4key' and c.get('hdr'):
        scenes += ['用中间关键帧控制商品展示动作节点', '明确需要1080p/4K或HDR的输出']
    if family.startswith('kling4'):
        differences += ['标准版可到30秒/4K；Flash固定720p、最长20秒。',
                        '参考接口使用参考数组；关键帧接口使用首帧。只有标准版关键帧接口支持尾帧与中间帧。']
    if family == 'happywan':
        differences += ['Standard与Prime输入能力相同；Prime的参考视频输入和输出单价不同。',
                        '尚无本账户的对照质量/耗时/成功率证据，不根据Prime名称承诺更高质量或更快。']
    if family == 'wan3':
        differences += ['Prime的供应商定位为高速档，输入范围与标准版相同；实际排队/耗时需实测，不承诺账户成功率。']
    prompt_guidance = ['明确写主体、动作、镜头、光线、时长及希望保持的产品细节；结果仍需检查，提示词不构成保真保证。']
    if family == 'kling4ref':
        prompt_guidance += ['按数组顺序使用@image_1、@video_1；不要引用未传入的素材名。']
    elif family == 'kling4key':
        prompt_guidance += ['传首帧时可引用@first_frame；只有标准版可在传入后引用@keyframe_1和@last_frame。']
    elif c.get('reference_images'):
        prompt_guidance += ['多参考案例按各类数组顺序描述Image1、Video1、Audio1；不要颠倒素材对应关系。']
    examples = [detailed_example(e, capabilities) for e in examples]
    guide = deepcopy({
        'model': model, 'guide_version': 4, 'capabilities': capabilities,
        'output_spec': capabilities['output_spec'],
        'characteristics': c['use_for'], 'suitable_scenarios': scenes, 'differences': differences,
        'prompt_guidance': prompt_guidance,
        'limitations': [capabilities['reference_guidance'], capabilities['audio_guidance'],
                        '指南覆盖当前MCP实际开放的能力；不能把上游模型的全部能力视为已开放参数。',
                        '素材可访问性、尺寸、格式和总时长由实际素材及供应商校验决定；不承诺成片质量或速度。'],
        'parameter_usage': {'supported': supported, 'unsupported': unsupported,
                            'media_and_modes': capabilities['reference_guidance'],
                            'output_geometry': capabilities['output_spec']['ratio_guidance'],
                            'audio': capabilities['audio_guidance'],
                            'estimate': '先用estimate_video_cost(input=最终创作参数)查询；metadata每项绑定reference_video_urls的index/url及duration_seconds/source，不伪造时长。',
                            'max_estimated_credits': '可选本地估算预算；不完整/过期/冲突报价或用户声明时长无法通过。不是KIE最终扣费锁价；同键原任务仍可恢复。',
                            'request_key': '每个新创作生成新的8–80位字母/数字/下划线/连字符键；结果不确定时保留原键和参数。'},
        'billing': c.get('billing_guidance', '直接消耗个人KIE余额；费用依模型、时长、分辨率和音频而变。'),
        'examples_are_templates': True,
        'example_replacement_rules': [
            '所有example.com URL均为占位，不是已上传或可用的素材；替换为真实上传返回的url或可访问的HTTPS媒体地址。',
            'request_key必须替换为本次真实创作的新键；不要把模板常量用于真实任务。',
            '本地图片用实际附件路径调用upload_local_image；HTTP客户端需自行提供真实字节给upload_image。',
            '把create_video返回的task_id替换进follow_up；不得猜测task_id或因等待超时重新创建。',
        ],
        'execution_policy': '获取指南是只读操作。不要自动执行案例或为了运行有声案例自动同意音频。创建必须对应用户真实需求。',
        'validation_scope': '案例校验覆盖真实MCP参数解析、返回值衔接、任务状态协调及异常恢复分支；外部OSS/KIE和持久存储使用替身，不代表素材可访问、供应商成功、客户端播放或成片质量已验证。',
        'examples': examples,
    })
    guide['tutorial'] = tutorial(guide)
    guide['example_index'] = [
        {'id': e['id'], 'scenario': e['scenario'], 'detail_tool': {
            'name': 'get_video_model_example', 'arguments': {'model': model, 'example_id': e['id']}}}
        for e in examples
    ]
    return guide


def model_example(model, example_id):
    guide = model_guide(model)
    for example in guide['examples']:
        if example['id'] == example_id:
            return {'model': model, 'guide_version': guide['guide_version'],
                    'capabilities': guide['capabilities'], 'output_spec': guide['output_spec'], 'parameter_usage': guide['parameter_usage'],
                    'examples_are_templates': True, 'example_replacement_rules': guide['example_replacement_rules'],
                    'validation_scope': guide['validation_scope'], 'example': example}
    raise ValueError('Unknown example_id for this model; call get_video_model_guide for example_index')
