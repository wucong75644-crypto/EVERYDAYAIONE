"""Verify the new receipt event against existing scheduled and video services."""
from copy import deepcopy
from types import SimpleNamespace

import psycopg
from psycopg.types.json import Jsonb
import pytest

from services.task_execution import host_events as host
from services.task_execution.receipt_continuation import continuation_payload
from tests.test_task_host_events_postgres import UP, DOWN, tamper
from tests.test_task_execution_receipt_continuation_postgres import (
    future_db, scheduled_db, controls_db, continuation_db, children_db, native_result_db,
    operation_db, task_db, composition_db, ecom_db, isolated_db, source_case, claim_internal, scoped,
)
from tests.test_task_execution_video_queue_postgres import (
    video_db, owned_host,
    test_video_receipt_uses_original_actor_queue_and_preserves_frozen_context as video_case,
)


def receipt_sql(path):
    # This fixture contains the native receipt schemas, without followup tables.
    # The full upgrade and downgrade run in test_task_host_events_postgres.
    blocks = [block for block in path.read_text().split('DO $migration$')[1:]
              if '_agent_receipt_continuation(' in block]
    assert len(blocks) == 2
    return 'SET LOCAL ROLE everydayai;\n' + ''.join('DO $migration$' + block for block in blocks) + 'RESET ROLE;'


@pytest.fixture(scope='module')
def receipt_db(video_db):
    with psycopg.connect(video_db) as c:
        c.execute(receipt_sql(UP))
    yield video_db
    with psycopg.connect(video_db) as c:
        c.execute(receipt_sql(DOWN))


@pytest.mark.asyncio
async def test_video_event_survives_host_wording_change(receipt_db, monkeypatch):
    monkeypatch.setattr(host, 'RECEIPT_INSTRUCTION', '新的宿主提示')
    await video_case(receipt_db, 'normal')


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['positive', 'lost_return', 'form_cancelled', 'failed'])
async def test_receipt_event_checks_domain_facts_and_source(receipt_db, mode, monkeypatch):
    f, state, _, io, _ = await source_case(receipt_db, mode)
    with scoped(f) as c:
        queued = c.execute('SELECT refresh_agent_task_receipt_events(%s)', (f['task'],)).fetchone()[0]
    task, claim = claim_internal(f, queued['task_id'])
    with scoped(f) as c:
        bundle = c.execute('SELECT load_agent_receipt_continuation(%s,%s)',
                           (claim.task_id, claim.execution_token)).fetchone()[0]
        scope = SimpleNamespace(actor_user_id=f['user'], **state.execution_identity.model_dump())
        payload, _ = continuation_payload(bundle, task=task, claim=claim, execution_scope=scope)
        monkeypatch.setattr(host, 'RECEIPT_INSTRUCTION', '新说明')
        assert '新说明' in host.project_host_message(payload['messages'][-1])['content']

        def apply(record):
            return c.execute('SELECT apply_agent_receipt_continuation(%s,%s,%s,%s)',
                             (claim.task_id, claim.execution_token, state.revision, Jsonb(record))).fetchone()[0]

        changed = deepcopy(payload)
        changed['messages'][-1][host.EVENT]['facts']['native_facts'][0]['operation_id'] = 'wrong'
        for forged in [changed, *tamper(payload)]:
            with pytest.raises(psycopg.Error, match='TASK_RECEIPT_INPUT_UNVERIFIED'), c.transaction():
                apply(forged)
        assert apply(payload)['outcome'] == 'saved'
        io.assert_awaited_once()
