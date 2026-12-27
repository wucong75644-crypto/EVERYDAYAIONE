"""Final strict-body outcomes before any registration or authorization."""
import json

import pytest

from services.task_execution import structured_skill_reply as strict


def draft(source, *, count=3, image=True):
    parsed = strict.SkillDraft(strict.response_format(count, image_plan=image),
                               '【模板占位语】', image_count=count if image else None)
    raw = source if isinstance(source, str) else json.dumps(source, ensure_ascii=False)
    parsed.feed(raw[:17])
    parsed.feed(raw[17:])
    return parsed


def reply(*texts):
    return {'shared_blocks': [], 'items': [
        {'blocks': [{'markdown': text, 'purpose': 'input'}]} for text in texts
    ]}


def rejected(result):
    assert result.document is result.clarification is None
    assert '尚未保存' in result.notice
    assert 'private' not in repr(result)
    return result.failure


@pytest.mark.parametrize('image', [False, True])
def test_closed_missing_positions_only(image):
    result = draft(reply('private'), image=image).finalize('stop')
    assert rejected(result)['missing_items'] == [2, 3]
    assert result.failure['expected_count'] == 3 and result.failure['actual_count'] == 1
    assert '第2项' in result.notice and '第3项' in result.notice


@pytest.mark.parametrize('reason,calls,code', [
    ('length', False, 'length'), ('private', False, 'interrupted'),
    (None, False, 'interrupted'), ('stop', True, 'unexpected_calls'),
])
def test_finish_boundary_precedes_complete_body(reason, calls, code):
    parser = draft(reply('private', 'B', 'C'))
    result = parser.finalize(reason, has_calls=calls)
    assert rejected(result) == {'stage': 'response', 'code': code}
    assert parser.completed() is None and parser.feed('more') == ''
    assert parser.finalize('stop') is result


@pytest.mark.parametrize('raw', [
    '', '{"shared_blocks":[],"items":[{"blocks":[{"markdown":"private',
    '{"items":[],"items":[],"shared_blocks":[]}', '{"private":NaN}', r'{"private":"\ud800"}',
])
def test_unusable_json_never_invents_positions(raw):
    failure = rejected(draft(raw).finalize('stop'))
    assert failure['stage'] == 'json' and 'missing_items' not in failure


def test_byte_limit_excludes_valid_prefix(monkeypatch):
    body = json.dumps(reply('甲', '乙', '丙'), ensure_ascii=False)
    monkeypatch.setattr(strict, 'MAX_BYTES', len(body.encode()))
    parser = draft(body)
    parser.feed(' ')
    assert rejected(parser.finalize('stop'))['stage'] == 'bytes'
    assert rejected(draft(chr(0xd800) + body).finalize('stop'))['stage'] == 'bytes'


def test_clarification_requires_exclusive_authorized_shape():
    question = dict(reply(), clarification='  请提供尺寸？  ')
    parser = draft(question)
    result = parser.finalize('stop')
    assert result.clarification == parser.clarification == '请提供尺寸？'
    assert result.document is result.failure is None and result.notice == ''
    for body in [dict(question, clarification=' '), dict(reply('private'), clarification='继续？'),
                 dict(question, shared_blocks=reply('private')['items'][0]['blocks'])]:
        assert rejected(draft(body).finalize('stop'))['code'] == 'invalid_clarification'
    rejected(draft(question, image=False).finalize('stop'))


def test_positions_use_typed_schema_paths_only():
    source = reply('A', 'private', '')
    source['items'][1]['private.items[0]'] = 'private'
    source['items[0].private'] = 'private'
    assert rejected(draft(source).finalize('stop'))['invalid_items'] == [2, 3]


def test_template_and_display_only_inputs_are_not_deliverable():
    source = reply('A', '【模板占位语】', 'private')
    source['items'][2]['blocks'][0]['purpose'] = 'display'
    assert rejected(draft(source).finalize('stop'))['invalid_items'] == [2, 3]


def test_visible_equality_and_verbatim_output():
    source = reply('  【自拟标题】  ', '第二段', '第三段')
    parser = draft(source)
    parser.visible += 'private'
    assert rejected(parser.finalize('stop'))['code'] == 'visible_mismatch'
    parser = draft(source)
    result = parser.finalize('stop')
    assert result.document is parser.completed()
    assert result.failure is result.clarification is None
    assert result.document['items'][0]['blocks'][0]['text'] == '  【自拟标题】  '


def test_contract_fields_are_bounded_and_ignore_forged_keys():
    body = reply('A', 'B', 'C')
    body['items'][1]['blocks'][0]['purpose'] = 'private'
    body['items'][2]['private.items[0]'] = 'private'
    failure = rejected(draft(body).finalize('stop'))
    assert failure['fields'] == ['$.items[2].blocks[1].purpose', '$.items[3]']
    failure = rejected(draft({'shared_blocks': [], 'items': [None] * 2000}).finalize('stop'))
    assert failure['actual_count'] == 2000 and len(failure['fields']) <= 4
    assert failure['invalid_items'] == [1, 2, 3]
    assert len(str(failure)) < 500


@pytest.mark.parametrize('raw', ['["private"]', 'false', 'null', '12', '"private"'])
def test_non_object_is_a_root_problem(raw):
    failure = rejected(draft(raw).finalize('stop'))
    assert failure == {'stage': 'protocol', 'code': 'invalid_schema', 'fields': ['$']}
