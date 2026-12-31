"""Website merge against isolated PostgreSQL, including desktop RLS and late FK failure."""
from uuid import uuid4

import pytest

from core.local_db import LocalDBClient
from services.wecom_account_merge import MergeBlocked, merge_users
from tests import test_desktop_ledger as ledger_tests

pool = ledger_tests.pool
subject = ledger_tests.subject


@pytest.fixture(scope='module')
def db(pool):
    with pool.connection() as conn:
        conn.execute("""
            ALTER TABLE users ADD COLUMN login_methods jsonb DEFAULT '["phone"]';
            ALTER TYPE credits_change_type ADD VALUE IF NOT EXISTS 'merge';
            CREATE TABLE wecom_user_mappings(id serial PRIMARY KEY, user_id uuid, corp_id text,
                wecom_userid text, channel text, wecom_nickname text);
            CREATE TABLE admin_action_logs(target_user_id uuid);
            CREATE TABLE image_generations(user_id uuid);
            CREATE TABLE tasks(user_id uuid);
            CREATE TABLE scheduled_tasks(user_id uuid REFERENCES users(id) ON DELETE CASCADE);
            CREATE TABLE scheduled_task_drafts(user_id uuid REFERENCES users(id) ON DELETE CASCADE);
            CREATE TABLE user_subscriptions(user_id uuid);
            CREATE TABLE user_memory_settings(user_id uuid);
        """)
    client = LocalDBClient.__new__(LocalDBClient)
    client._pool = pool
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize('protected', [True, False])
async def test_merge_rolls_back_all_writes_or_commits_once(pool, db, subject, protected):
    ledger, actor = subject
    keep, remove, wecom = str(uuid4()), actor.user_id, str(uuid4())
    if protected:
        ledger_tests.reserve(ledger, actor)
    with pool.connection() as conn:
        conn.execute('INSERT INTO users(id,credits) VALUES(%s,10)', (keep,))
        conn.execute('INSERT INTO conversations(id,user_id) VALUES(%s,%s)', (keep, remove))
        conn.execute("INSERT INTO wecom_user_mappings(user_id,corp_id,wecom_userid) VALUES(%s,'corp',%s)",
                     (remove, wecom))
        conn.execute('INSERT INTO user_subscriptions VALUES(%s)', (remove,))
    args = db, keep, remove, wecom, 'corp', 'nickname'
    with pytest.raises(MergeBlocked, match='绑定已变化'):
        await merge_users(db, keep, remove, wecom, 'wrong-corp', 'nickname')
    if protected:
        for _ in range(2):
            with pytest.raises(MergeBlocked, match='小蓝交易记录'):
                await merge_users(*args)
        assert ledger_tests.balance(pool, actor) == 92
    else:
        await merge_users(*args)
        with pytest.raises(MergeBlocked, match='账号状态已变化'):
            await merge_users(*args)
    expected = remove if protected else keep
    with pool.connection() as conn:
        assert conn.execute('SELECT credits FROM users WHERE id=%s', (keep,)).fetchone()[0] == (10 if protected else 110)
        assert conn.execute('SELECT user_id::text FROM conversations WHERE id=%s', (keep,)).fetchone()[0] == expected
        assert conn.execute('SELECT user_id::text FROM wecom_user_mappings WHERE wecom_userid=%s',
                            (wecom,)).fetchone()[0] == expected
        assert conn.execute('SELECT count(*) FROM user_subscriptions WHERE user_id=%s',
                            (remove,)).fetchone()[0] == int(protected)
        assert conn.execute("SELECT count(*) FROM credits_history WHERE user_id=%s AND change_type='merge'",
                            (keep,)).fetchone()[0] == int(not protected)


@pytest.mark.asyncio
async def test_bind_conflict_redirect_explains_recovery_without_login():
    from unittest.mock import AsyncMock, patch
    from urllib.parse import parse_qs, urlsplit

    from api.routes.wecom_auth import oauth_callback

    svc = AsyncMock()
    svc.validate_state.return_value = {'type': 'bind', 'user_id': 'test-user'}
    svc.exchange_code.return_value = {'userid': 'test-wecom'}
    message = '无法自动合并，请使用原账号登录'
    svc.bind_account.side_effect = MergeBlocked(message)
    with patch('api.routes.wecom_auth.get_settings') as settings:
        settings.return_value.frontend_url = 'https://example.invalid'
        response = await oauth_callback(code='code', state='state', svc=svc)
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.headers['location']).query) == {
        'error': ['merge_blocked'], 'message': [message],
    }
    svc.login_or_create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["scheduled_tasks", "scheduled_task_drafts"])
async def test_merge_cannot_cascade_scheduled_history(pool, db, subject, table):
    _, actor = subject
    keep, old, external = str(uuid4()), actor.user_id, str(uuid4())
    with pool.connection() as conn:
        conn.execute("INSERT INTO users(id,credits) VALUES(%s,10)", (keep,))
        conn.execute(f"INSERT INTO {table}(user_id) VALUES(%s)", (old,))
        conn.execute("INSERT INTO wecom_user_mappings(user_id,corp_id,wecom_userid) VALUES(%s,'corp',%s)",
                     (old, external))
    with pytest.raises(MergeBlocked, match='定时任务'):
        await merge_users(db, keep, old, external, 'corp', 'test')
    with pool.connection() as conn:
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE user_id=%s", (old,)).fetchone() == (1,)
        assert conn.execute("SELECT credits FROM users WHERE id=%s", (keep,)).fetchone() == (10,)
