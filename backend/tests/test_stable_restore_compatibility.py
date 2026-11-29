"""Restored runtime reads newer stored advice without exposing new behavior."""
import copy

import pytest

from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
from services.tools.argument_validation import _issues


@pytest.mark.parametrize('scope', [None, {'after_images': 'terminal', 'evidence': ['做一张']},
                                 {'after_images': 'continue', 'evidence': ['做好后比较']}])
def test_newer_stored_advice_is_read_only_and_not_model_contract(scope):
    raw = {'size': {'aspect_ratio': '1:1', 'resolution': '1K'},
           'image_completion_scope': scope}
    original = copy.deepcopy(raw)
    frame = ImageRequestContext.model_validate(raw)
    expected = ImageRequestContext.model_validate({'size': raw['size']})
    assert frame.model_dump(mode='json') == expected.model_dump(mode='json')
    assert raw == original
    schema = ImageRequestContext.model_json_schema()
    assert 'image_completion_scope' not in schema['properties']
    assert _issues(raw, schema, image_hints=False)


def test_other_unknown_fields_remain_rejected():
    with pytest.raises(ValueError):
        ImageRequestContext.model_validate({'invented_approval': True})
