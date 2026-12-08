"""Stable host call identities reuse native SQL acceptance and budget fences."""
from concurrent.futures import ThreadPoolExecutor

from services.handlers.chat_image_request import freeze_image_request
from services.task_execution.saved_image_dispatch import prepare
from tests.test_saved_image_dispatch import selected_case
from tests.test_chat_image_lifecycle_postgres import isolated_db, facts, accept, connection  # noqa: F401


async def test_concurrent_replays_of_six_host_calls_create_six_tasks_and_reserve_once(facts):
    r, p, h, q, row = await selected_case()
    calls = await prepare(r, q, p)
    snapshots = [freeze_image_request({'mode': 'text_to_image', 'prompt': f'完整已保存提示词{i}'}, [],
        origin={**facts['snapshot']['origin'], 'tool_call_id': c['id']}, max_requests=15, max_credits=100)
        for i, c in enumerate(calls)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        receipts = list(pool.map(lambda snapshot: accept(facts, snapshot), snapshots + snapshots))
    assert len({r['task_id'] for r in receipts}) == 6
    assert len({r['message_id'] for r in receipts}) == 6
    assert sum(r['outcome'] == 'accepted' for r in receipts) == 6
    with connection(facts) as db:
        params = db.execute('SELECT request_params FROM tasks WHERE id=%s', (facts['parent'],)).fetchone()[0]
        assert params['_media_budget_v1']['requests'] == 6
        assert params['_media_budget_v1']['reserved_credits'] == sum(s['estimated_credits'] for s in snapshots)
        assert params['actor_checkpoint'] == 'preserve'
