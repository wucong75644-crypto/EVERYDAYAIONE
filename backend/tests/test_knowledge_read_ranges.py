"""Read receipt coverage using in-memory cursors only."""
from unittest.mock import MagicMock, Mock

import pytest

from services.knowledge_workspace import answer_plan, chat
from services.knowledge_workspace.grounding import GroundingError


def _run(text):
    item = dict(handle="rule", id="id", type="object", title="规则", revision=1)
    run = chat.KnowledgeRun(MagicMock(), "snapshot", {
        "read_protocol": "hierarchical-v1", "items": [item], "refs": [],
    })
    run.revalidate = Mock()
    run._authorize = Mock()
    run._text = Mock(return_value=text)
    cursor = run.repo.cursor.return_value.__enter__.return_value
    return run, cursor, item


def _receipt(start, end, handle="rule"):
    return dict(item_handle=handle, start_offset=start, end_offset=end, state="body_partial")


@pytest.mark.parametrize("text, spans, ready", [
    ("abcdefgh", [(4, 8), (2, 4), (0, 3), (2, 4)], True),
    ("abcdefgh", [(0, 6), (1, 2), (6, 8)], True),
    ("abcdefgh", [(0, 3), (4, 8)], False),
    ("abcdefgh", [(3, 8)], False),
    ("", [], False),
    ("", [(0, 0)], True),
])
def test_same_receipts_across_rule_framework_and_route(text, spans, ready):
    run, cursor, item = _run(text)
    # A different handle cannot fill a gap or supply a missing receipt.
    rows = [_receipt(0, 8, "other"), *[_receipt(a, b) for a, b in spans]]
    ordered = sorted(rows, key=lambda row: row["start_offset"])
    cursor.fetchall.return_value = ordered
    assert run._coverage(cursor, [item])["full_framework_ready"] is ready

    plan = {"reason": "hierarchical_route", "items": [{"next_step": {"item_handles": ["rule"]}}]}
    state = {"directory_navigation": {"plan": plan}, "route_rule_requirements": {"other": ["rule"]}}
    # The route query has no ORDER BY. Its consumer must sort before merging.
    cursor.fetchone.return_value = {"state": state}
    cursor.fetchall.return_value = rows
    assert (answer_plan.route_checkpoint_message(run) is not None) is ready

    cursor.fetchone.side_effect = [{"enabled": True}, {"state": state}, {"state": state}]
    cursor.fetchall.side_effect = [ordered, []]
    run._authorize.reset_mock()
    if ready:
        assert run.grounding_sources()
    else:
        with pytest.raises(GroundingError, match="GROUNDING_RULES_INCOMPLETE"):
            run.grounding_sources()
    run._authorize.assert_any_call(cursor, item)


def test_reading_all_extracted_text_does_not_complete_truncated_file_or_external_link():
    run, cursor, item = _run("abc")
    item.update(type="file", external_link=True)
    run._file_view = Mock(return_value={"extracted_text": "abc", "text_status": "truncated"})
    cursor.fetchall.return_value = [_receipt(0, 3)]
    assert run._coverage(cursor, [item])["missing_handles"] == ["external:rule", "rule"]


def test_route_still_rechecks_current_access_before_using_complete_receipts():
    run, cursor, item = _run("abc")
    plan = {"reason": "hierarchical_route", "items": [{"next_step": {"item_handles": ["rule"]}}]}
    cursor.fetchone.return_value = {"state": {"directory_navigation": {"plan": plan}}}
    cursor.fetchall.return_value = [_receipt(0, 3)]
    run._authorize.side_effect = PermissionError("revoked")
    with pytest.raises(PermissionError, match="revoked"):
        answer_plan.route_checkpoint_message(run)
    run._authorize.assert_called_once_with(cursor, item)
    run._text.assert_not_called()
