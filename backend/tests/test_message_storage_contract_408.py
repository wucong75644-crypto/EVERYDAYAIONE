"""Message publication must preserve JSON arrays and settle the original transaction."""
from concurrent.futures import ThreadPoolExecutor
import json
from uuid import uuid4

import psycopg
import pytest

from tests import test_task_execution_video_queue_postgres as video
from tests.test_task_execution_video_queue_postgres import (  # noqa: F401
    children_db, composition_db, continuation_db, controls_db, ecom_db, future_db,
    isolated_db, native_result_db, operation_db, owned_host, scheduled_db, task_db, video_db,
)

UP = video.ROOT / "migrations/408_agent_video_message_content.sql"
DOWN = video.ROOT / "migrations/rollback/408_agent_video_message_content_rollback.sql"


def _record(f):
    with psycopg.connect(f["dsn"]) as db:
        row, = db.execute("""
            SELECT m.id, tx.id, t.external_task_id, t.status, m.status, tx.status,
                   tx.amount, u.credits, t.credits_used, m.credits_cost, m.content
            FROM tasks t JOIN messages m ON m.id=t.assistant_message_id
            JOIN credit_transactions tx ON tx.task_id=t.id JOIN users u ON u.id=t.user_id
            WHERE t.id=%s
        """, (f["child"],)).fetchall()
        return row


def _settling(dsn, mode):
    f = video.setup(dsn, model_directed=True)
    token = video.dispatch(f)
    task = f["child"]
    if mode == "expired":
        video.rpc(f, "mark_agent_video_uncertain", p_task_id=task, p_claim_token=token)
        with psycopg.connect(dsn) as db:
            db.execute("""
                UPDATE tasks SET request_params=jsonb_set(request_params,
                  '{_agent_video_lifecycle_v1,uncertain_deadline}',to_jsonb(now()-interval '1 second'))
                WHERE id=%s
            """, (task,))
    else:
        external = str(uuid4())
        video.rpc(f, "bind_agent_video_submission", p_task_id=task, p_claim_token=token,
                  p_external_task_id=external)
        result = {"task_id": external, "status": mode}
        if mode == "success":
            result["video_url"] = "https://provider.invalid/temp.mp4"
        else:
            result["error"] = "provider failed"
        video.rpc(f, "record_agent_video_result", p_task_id=task, p_external_task_id=external,
                  p_result=result)
    if mode == "success":
        asset = video.register_output(f)
        return f, [{"type": "video", **{k: asset[k] for k in ("asset_id", "url", "content_sha256")}}]
    return f, [{"type": "text", "text": "failure"}]


def test_legacy_text_publication_retains_json_array(video_db):
    with psycopg.connect(video_db) as db:
        for migration in (UP, DOWN):
            db.execute(migration.read_text())
    f, content = _settling(video_db, "success")
    video.rpc(f, "publish_agent_video", p_task_id=f["child"], p_status="completed", p_content=content)
    assert json.loads(_record(f)[-1]) == content


@pytest.mark.parametrize("mode", ["success", "failed", "expired"])
def test_jsonb_recovery_after_message_failure_settles_once(video_db, mode):
    # Each test has a separate interval on this module's disposable database.
    with psycopg.connect(video_db) as db:
        db.execute("ALTER TABLE messages ALTER COLUMN content TYPE jsonb USING content::jsonb")
    try:
        f, content = _settling(video_db, mode)
        terminal = "completed" if mode == "success" else "failed"

        def publish():
            return video.rpc(f, "publish_agent_video", p_task_id=f["child"], p_status=terminal,
                             p_content=content, p_platform_pays=mode == "expired")["outcome"]

        before = _record(f)
        assert before[5:8] == ("pending", 10, 90)
        with psycopg.connect(video_db) as db:
            db.execute(UP.read_text())
            db.execute(DOWN.read_text())
        with pytest.raises(psycopg.errors.DatatypeMismatch):
            publish()
        assert _record(f) == before

        with psycopg.connect(video_db) as db:
            db.execute(UP.read_text())
        assert _record(f) == before
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(lambda _: publish(), range(2))) == ["published", "replay"]
        after = _record(f)
        assert after[:5] == (*before[:3], terminal, terminal)
        assert after[5:10] == (("confirmed", 10, 90, 10, 10) if mode == "success"
                                else ("refunded", 10, 100, 0, 0))
        assert after[-1] == content
        assert publish() == "replay"
        assert video.claim(f)[1]["outcome"] == "not_queued"
        assert _record(f) == after
    finally:
        with psycopg.connect(video_db) as db:
            db.execute(DOWN.read_text())
            db.execute("ALTER TABLE messages ALTER COLUMN content TYPE text USING content::text")
