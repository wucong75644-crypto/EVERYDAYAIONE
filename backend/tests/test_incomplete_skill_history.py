"""A previous draft is history, never an active Skill or permission."""
from types import SimpleNamespace

from services.handlers.chat.content_stream import delivery_id
from services.handlers.chat.outcome_builder import build_content_parts
from services.handlers.chat_context.history_loader import _row_to_oai_messages
from services.handlers.chat_context.history_outcomes import archived_outcome_content
from services.task_execution import content_delivery
from services.task_execution.save_parameter_repair import failure_notice


MANUAL = {'type': 'skill_step', 'step_id': 'manual-skill', 'status': 'completed',
          'name': '商品陈列', 'revision': 'version-23', 'reason': 'PRIVATE_REASON'}


def save_failure():
    runtime = SimpleNamespace(task_id='task', turn_id='turn', checkpoint_base={})
    runtime.checkpoint_base[content_delivery.KEY] = {
        'owner_task_id': runtime.task_id, 'input_revision': content_delivery.input_revision(runtime, None),
        'logical_delivery_id': delivery_id(runtime)}
    return failure_notice(runtime, None)


def project(*blocks):
    parts = build_content_parts(list(blocks), fallback_text='')
    row = {'role': 'assistant', 'content': [p.model_dump(mode='json') for p in parts]}
    messages, _ = _row_to_oai_messages(row, 0)
    assert [m['role'] for m in messages] == ['assistant']
    return messages[0]['content']


def test_manual_selection_and_unsaved_status_survive_archival_without_activation():
    history = project(MANUAL, {'type': 'text', 'text': '原稿', 'content_incomplete': True},
                      save_failure())
    facts = archived_outcome_content(history)
    assert '用户手选' in facts and '商品陈列' in facts and 'version-23' in facts
    assert '保存失败' in facts and '正文未完整交付' in facts and '不代表当前启用或授权' in facts
    assert 'PRIVATE_REASON' not in history and '已登记并展示正文' not in history
    assert '原稿' in history and '原稿' not in facts


def test_no_failed_save_inferred_from_prose_preview_or_question():
    notice = save_failure()
    for block in ({**notice, 'content_delivery_id': None}, {**notice, 'text': '保存失败'},
                  {**notice, 'content_incomplete': False}):
        facts = archived_outcome_content(project(MANUAL, block)) or ''
        assert '保存失败' not in facts
    saved = project(MANUAL, {'type': 'text', 'text': '成稿', 'content_artifact_id': 'registered'})
    assert '已登记并展示正文' in saved and '用户手选' not in saved


def test_unconfirmed_or_dynamic_activation_is_not_a_manual_choice():
    history = project({**MANUAL, 'status': 'error'}, {**MANUAL, 'step_id': 'model-call'},
                      {**MANUAL, 'step_id': 'session-skill:fixed'}, save_failure())
    assert '商品陈列' not in history and '用户手选' not in history
    assert '保存失败' in history
