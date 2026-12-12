"""Geometry expectations must match the wire mode without inventing measured pixels."""
import pytest
from services import kie_video_mcp as service
from services.kie_video_models import MODELS, public_catalog
from services.kie_video_output_spec import output_spec, output_expectation
from services.kie_video_requests import VideoRequest, input_contract
from tests.test_kie_video_model_guides import isolated, content, CASES


@pytest.mark.parametrize('model', MODELS)
async def test_every_model_exposes_same_geometry_policy_through_mcp(isolated, model):
    catalog = content(await service.mcp.call_tool('list_video_models', {}))
    entry = next(e for e in catalog['models'] if e['model'] == model)
    guide = content(await service.mcp.call_tool('get_video_model_guide', {'model': model, 'include_examples': False}))
    spec = output_spec(model)
    assert entry['output_spec'] == guide['output_spec'] == guide['tutorial']['output_geometry'] == spec
    assert guide['guide_version'] == 4
    assert spec['sources'] and spec['checked_at'] and spec['unknown_dimensions']
    assert spec['pixel_size_guaranteed'] is False
    assert entry['image_ratio'] == spec['ratio_guidance']
    assert input_contract(model)['output_spec'] == spec
    isolated[1].assert_not_awaited();isolated[2].assert_not_awaited();isolated[4].assert_not_called()


@pytest.mark.parametrize('model,example', CASES)
async def test_all_cases_geometry_tracks_actual_normalized_parameters(isolated, model, example):
    args = {k:v for k,v in example['create_video']['arguments'].items() if k != 'request_key'}
    request = VideoRequest(**args)
    wire = request.upstream()
    geometry = example['output_expectation']
    assert geometry['aspect_ratio_sent_upstream'] == ('aspect_ratio' in wire)
    assert geometry['actual_dimensions'] is None and not geometry['pixel_size_guaranteed']
    if geometry['ratio_control'] == 'source_frame':
        assert not geometry['requested_aspect_ratio_controls_output']
        assert geometry['expected_dimensions'] is None  # Sample URL does not prove the sample's pixel ratio.
    detail = content(await service.mcp.call_tool('get_video_model_example', {'model':model, 'example_id':example['id']}))
    assert detail['example']['output_expectation'] == geometry
    assert detail['output_spec'] == output_spec(model)
    assert detail['example']['dimension_example_notice']
    quote = content(await service.mcp.call_tool('estimate_video_cost', {'input': args}))
    assert quote['output_expectation'] == geometry
    assert 'output_expectation' not in wire
    isolated[2].assert_not_awaited()


@pytest.mark.parametrize('tier,size', [('720p',[960,960]),('1080p',[1440,1440])])
async def test_wan_flash_square_recommendation_distinguishes_tier_and_expected_pixels(isolated, tier, size):
    result = content(await service.mcp.call_tool('recommend_video_model', {
        'task':'商品缓慢旋转', 'operation':'image-to-video', 'requested_model':'wan/2-6-flash-image-to-video',
        'sources':[{'type':'image','role':'first_frame','width':800,'height':800}],
        'resolution':tier,'aspect_ratio':'1:1'}))
    geometry = result['output_expectation']
    assert result['decision_status'] == 'selected'
    assert geometry['resolution_tier'] == tier
    assert geometry['expected_aspect_ratio'] == '1:1' and geometry['expected_dimensions'] == size
    assert geometry['actual_dimensions'] is None and not geometry['source_dimensions_verified_by_server']
    assert not geometry['aspect_ratio_sent_upstream']
    isolated[2].assert_not_awaited()


def test_kling_and_wan_same_720p_tier_do_not_share_a_square_mapping():
    wan = output_expectation('wan/2-6-flash-image-to-video',resolution='720p',has_first_frame=True,
                             source_dimensions=[800,800],aspect_ratio='1:1')
    kling = output_expectation('kling-3.0/video',resolution='720p',has_first_frame=True,
                               source_dimensions=[800,800],aspect_ratio='1:1')
    assert wan['expected_dimensions'] == [960,960]
    assert kling['expected_dimensions'] == [720,720]


def test_kling_pro_square_conflict_is_never_resolved_by_guessing():
    geometry = output_expectation('kling-3.0/video',resolution='1080p',aspect_ratio='1:1')
    assert geometry['dimension_status'] == 'conflicting_documentation'
    assert geometry['expected_dimensions'] is None
    assert '1:1' not in output_spec('kling-3.0/video')['dimension_examples']['1080p']
    conflict = output_spec('kling-3.0/video')['conflicts'][0]
    assert conflict['document_body_dimensions'] != conflict['schema_description_dimensions']


@pytest.mark.parametrize('model', ['wan/3-0-video','wan/3-0-video-prime','happywan/video','happywan/video-prime'])
def test_adaptive_defaults_and_unknown_pixel_maps_are_explicit(model):
    spec = output_spec(model)
    assert spec['upstream_default_aspect_ratio'] == 'adaptive' and spec['mcp_default_aspect_ratio'] == '16:9'
    fixed = output_expectation(model,has_first_frame=True,source_dimensions=[800,800])
    assert fixed['ratio_control'] == 'requested_ratio' and fixed['expected_aspect_ratio'] == '16:9'
    assert fixed['expected_dimensions'] is None
    adaptive = output_expectation(model,aspect_ratio='adaptive',has_first_frame=True,source_dimensions=[800,800])
    assert adaptive['ratio_control'] == 'adaptive_media_and_intent'
    assert adaptive['expected_aspect_ratio'] is None and adaptive['expected_dimensions'] is None


@pytest.mark.parametrize('model', ['kling-4.0/keyframe-to-video','kling-4.0/flash-keyframe-to-video'])
async def test_ignored_requested_ratio_is_explained_in_recommendations(isolated, model):
    result = content(await service.mcp.call_tool('recommend_video_model', {
        'task':'静物展示', 'operation':'image-to-video', 'requested_model':model,'audio_mode':'native',
        'sources':[{'type':'image','role':'first_frame','width':800,'height':800}], 'aspect_ratio':'16:9'}))
    geometry = result['output_expectation']
    assert geometry['ratio_conflict'] and geometry['expected_aspect_ratio'] == '1:1'
    assert not geometry['requested_aspect_ratio_controls_output']
    assert geometry['aspect_ratio_sent_upstream'] == (model == 'kling-4.0/keyframe-to-video')
    assert any('不一致' in w for w in result['warnings'])
    isolated[2].assert_not_awaited()


@pytest.mark.parametrize('model', ['kling-4.0/reference-to-video','kling-4.0/flash-reference-to-video'])
def test_references_are_not_first_frames_and_auto_does_not_predict_size(model):
    fixed = output_expectation(model,aspect_ratio='16:9')
    assert fixed['ratio_control'] == 'requested_ratio' and fixed['aspect_ratio_sent_upstream']
    auto = output_expectation(model,aspect_ratio='auto')
    assert auto['expected_dimensions'] is None and auto['expected_aspect_ratio'] is None
    if 'flash' in model:
        assert fixed['expected_dimensions'] is None
    else:
        assert fixed['expected_dimensions'] == [1280,720]


@pytest.mark.parametrize('model', ['kling-2.6/text-to-video','kling-2.6/image-to-video'])
def test_kling26_does_not_invent_a_resolution_tier_or_size(model):
    spec = output_spec(model)
    assert spec['resolution_parameter'] is None and not spec['dimension_examples']
    geometry = output_expectation(model,has_first_frame=model.endswith('image-to-video'),source_dimensions=[800,800])
    assert geometry['resolution_tier'] is None and geometry['expected_dimensions'] is None


def test_unknown_source_and_unlisted_ratio_do_not_invent_dimensions():
    unknown = output_expectation('wan/2-6-flash-image-to-video',has_first_frame=True,resolution='720p')
    custom = output_expectation('wan/2-6-flash-image-to-video',has_first_frame=True,resolution='720p',source_dimensions=[777,1000])
    assert unknown['expected_aspect_ratio'] is None
    assert unknown['expected_dimensions'] is None and custom['expected_dimensions'] is None
    assert custom['expected_aspect_ratio'] == '777:1000'


def test_policy_results_are_independent_copies():
    original = output_spec('wan/2-6-flash-image-to-video')
    original['dimension_examples']['720p']['1:1'][0] = 1
    assert output_spec('wan/2-6-flash-image-to-video')['dimension_examples']['720p']['1:1'] == [960,960]


async def test_cost_comparison_does_not_claim_same_pixels_for_same_tier(isolated):
    result = content(await service.mcp.call_tool('recommend_video_model', {
        'task':'商品展示', 'operation':'image-to-video','priority':'cost','resolution':'720p','aspect_ratio':'1:1',
        'sources':[{'type':'image','role':'first_frame','width':800,'height':800}]}))
    scope = result['cost_comparison_scope']
    assert scope['equal_pixel_dimensions_verified'] is False
    candidates = {c['model']:c for c in result['candidates']}
    assert candidates['wan/2-6-flash-image-to-video']['output_expectation']['expected_dimensions'] == [960,960]
    assert candidates['kling-3.0/video']['output_expectation']['expected_dimensions'] == [720,720]
    isolated[2].assert_not_awaited()
