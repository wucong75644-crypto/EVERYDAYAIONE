"""Use the same saved-item boundary before and after decoding public references."""
import pytest
from jsonschema import Draft202012Validator

from services.task_execution import content_objects as co
from services.task_execution.content_blocks import MARKDOWN_FORMAT
from services.task_execution.content_reference_catalog import ContentReferences
from services.task_execution.contracts import TaskError
from services.tools.model_contracts import offered_argument_error


def group(version):
    return dict(artifact_id=f'saved-{version}', object_key='group', revision=version,
                format_contract={'text_format': MARKDOWN_FORMAT},
                shared_blocks=[dict(block_id='common', purpose='input')],
                items=[dict(item_index=1, plan_id='plain', blocks=[dict(block_id='body')]),
                       dict(item_index=2, plan_id='tagged', blocks=[
                           dict(block_id='description', purpose='display'),
                           dict(block_id='prompt', purpose='input')])])


@pytest.mark.parametrize('field,plain,tagged', [('item_index', 1, 2), ('plan_id', 'plain', 'tagged')])
def test_mixed_saved_items_require_explicit_blocks_only_without_own_input(field, plain, tagged):
    catalog = ContentReferences('turn')
    catalog.add(group(1))
    catalog.add(group(2))
    catalog.add(dict(artifact_id='saved-2', items=[dict(item_index=2)]))
    current, = catalog.available()
    schema = catalog.schema(co.selection_parameters(co.ImageContentReference))

    def valid(**fields):
        value = dict(content_ref=current, **fields)
        actual = offered_argument_error('generate_image', {'content_source': value},
            {'type': 'object', 'properties': {'content_source': schema}}, public=True)
        assert Draft202012Validator(schema).is_valid(value) == (actual is None)
        return actual is None

    assert valid(**{field: tagged})
    assert not valid(**{field: plain})
    assert valid(**{field: plain}, block_ids=['common', 'body'])
    assert not valid(**{field: tagged}, block_ids=[])
    assert not valid(**{field: tagged}, block_ids=['prompt', 'prompt'])
    with pytest.raises(TaskError, match='CONTENT_REFERENCE_VERSION_CHANGED'):
        catalog.decode(dict(content_ref=catalog.reverse['saved-1'], item_index=2), '$')
    with pytest.raises(TaskError, match='CONTENT_PLAN_SELECTION_CONFLICT'):
        catalog.decode(dict(content_ref=current, plan_id='tagged', item_index=1), '$')


def test_summary_cannot_reactivate_an_older_record_or_clear_origin():
    catalog = ContentReferences('turn')
    catalog.add(dict(group(1), root_task_id='original'))
    catalog.add(group(2))
    catalog.add({'artifact_id': 'saved-1', 'items': [{'item_index': 1}]})
    catalog.add(group(3), current=False)
    assert catalog.available() == [catalog.reverse['saved-2']]
    assert catalog.origins[catalog.reverse['saved-1']][0] == 'original'


def test_shared_input_alone_does_not_replace_explicit_block_selection():
    catalog = ContentReferences('turn')
    unmarked = group(1)
    unmarked['items'] = unmarked['items'][:1]
    catalog.add(unmarked)
    marked = dict(group(2), object_key='other')
    marked['items'][0]['blocks'][0]['purpose'] = 'input'
    catalog.add(marked)
    schema = catalog.schema(co.selection_parameters(co.ImageContentReference))
    validator = Draft202012Validator(schema)
    assert not validator.is_valid(dict(content_ref=catalog.reverse['saved-1'], item_index=1))
    assert validator.is_valid(dict(content_ref=catalog.reverse['saved-2'], item_index=1))
