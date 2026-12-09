"""Rollback reads deployed records without restoring output validation or repair."""
import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from services.task_execution import content_objects as co
from tests.test_content_objects import registered, ref


@pytest.mark.asyncio
async def test_post_release_artifact_remains_readable_and_byte_identical():
    r, p, h, q, row = await registered()
    artifact = co.objects(r.task_execution_state)[0]
    raw = json.loads(artifact.inline_text)
    raw['output_requirements'] = [{'skill_key': 'example-skill', 'revision': 'version-2',
        'contract': {'version': 1, 'sections': [{'heading': 'Historical heading', 'scope': 'item', 'require_body': True}]}}]
    inline = json.dumps(raw, ensure_ascii=False)
    updated = artifact.model_copy(update={'inline_text': inline, 'sha256': hashlib.sha256(inline.encode()).hexdigest()})
    r.task_execution_state = r.task_execution_state.model_copy(update={
        'artifacts': tuple(updated if a.id == artifact.id else a for a in r.task_execution_state.artifacts)})
    current, = co.catalog(r.task_execution_state)
    loaded, document, _ = co.load(r.task_execution_state, ref(current))
    assert len(document.items) == 3
    assert loaded.inline_text == inline and loaded.sha256 == updated.sha256
    assert 'output_requirements' not in current.get('format_contract', {})
    record = co.ContentRecord.model_validate_json(inline)
    assert 'output_requirements' not in record.model_dump()
    assert 'output_requirements' not in co.ContentRecord.model_json_schema().get('properties', {})
    with pytest.raises(ValidationError):
        co.ContentRecord.model_validate({**raw, 'unrecognized_field': True})
    h._execute_tool_calls.assert_not_awaited()


def test_rollback_removes_auto_rewrite_and_stream_replacement():
    root = Path(__file__).resolve().parents[1]
    assert not (root / 'services/task_execution/content_output_repair.py').exists()
    assert not (root / 'services/task_execution/skill_output_contract.py').exists()
    engine = (root / 'services/handlers/chat/execution_engine.py').read_text()
    assert 'content_output_repair' not in engine
    assert 'content_replaces_delivery_id' not in engine
