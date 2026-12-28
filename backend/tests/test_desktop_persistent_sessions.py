"""Real socket-only PG and Redis; no configured databases."""
import getpass
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from core.local_db import LocalDBClient
from services.desktop_sessions import Denied, PersistentDesktopSessions
from tests import test_desktop_sessions as session_helpers
from tests.test_desktop_sessions import START, VERIFIER, race

isolated_redis = session_helpers.isolated_redis

SQL = Path(__file__).parents[1] / 'migrations'
ORG, USER = str(uuid4()), str(uuid4())


@pytest.fixture(scope="module")
def database(chat_image_postgres_socket):
    dsn = make_conninfo(host=chat_image_postgres_socket, dbname='postgres', user=getpass.getuser())
    with psycopg.connect(dsn) as conn:
        conn.execute("""CREATE ROLE everydayai_owner; CREATE ROLE everydayai;
            GRANT CREATE ON SCHEMA public TO everydayai, everydayai_owner;
            SET LOCAL ROLE everydayai;
            CREATE TABLE users(id uuid PRIMARY KEY, status text);
            CREATE TABLE organizations(id uuid PRIMARY KEY, status text);
            CREATE TABLE org_members(org_id uuid,user_id uuid,status text);""")
        conn.execute("INSERT INTO users VALUES (%s,'active')", (USER,))
        conn.execute("INSERT INTO organizations VALUES (%s,'active')", (ORG,))
        conn.execute("INSERT INTO org_members VALUES (%s,%s,'active')", (ORG, USER))
        conn.execute((SQL / '400_desktop_sessions.sql').read_text())
    client = LocalDBClient(make_conninfo(dsn, options='-c role=everydayai'))
    try:
        yield client, dsn
    finally:
        client.close()


@pytest.fixture
def device(database, isolated_redis):
    return PersistentDesktopSessions(isolated_redis, lambda *_: True, db=database[0],
                                     enabled_orgs=[ORG], access_seconds=60, family_seconds=600)


def issue(device):
    owner = device.start(**(START | dict(org_id=ORG)))
    aid = owner['attempt_id']
    device.verified(aid, method='wecom_qr', org_id=ORG, user_id=USER)
    code = device.result(aid, owner['attempt_secret'])['code']
    return dict(client_id=device.CLIENT, attempt_id=aid, code=code, code_verifier=VERIFIER)


def test_restored_redis_cannot_reissue_or_revive(device, isolated_redis):
    grant = issue(device)
    key = 'xl:desktop:attempt:' + grant['attempt_id']
    snapshot = isolated_redis.get(key)
    tokens = device.exchange(**grant)
    assert device.access(tokens['access_token'], ORG) == USER
    rotated = device.refresh(tokens['refresh_token'])
    device.logout(tokens['access_token'], tokens['refresh_token'], ORG)
    isolated_redis.set(key, snapshot, ex=60)
    with pytest.raises(Denied):
        device.exchange(**grant)
    with pytest.raises(Denied):
        device.access(rotated['access_token'], ORG)


def test_parallel_refresh_replay_revokes_only_own_family(device):
    first, second = [device.exchange(**issue(device)) for _ in range(2)]
    results = race(lambda _: device.refresh(first['refresh_token']), n=4)
    assert len(results) == 1
    with pytest.raises(Denied):
        device.access(results[0]['access_token'], ORG)
    assert device.access(second['access_token'], ORG) == USER


def test_restore_cancelled_grant(device, isolated_redis):
    owner = device.start(**(START | dict(org_id=ORG)))
    aid, secret = owner['attempt_id'], owner['attempt_secret']
    device.verified(aid, method='wecom_qr', org_id=ORG, user_id=USER)
    grant = device.result(aid, secret)
    key = 'xl:desktop:attempt:' + aid
    snapshot = isolated_redis.get(key)
    device.cancel(aid, secret)
    isolated_redis.set(key, snapshot, ex=60)
    with pytest.raises(Denied):
        device.exchange(client_id=device.CLIENT, attempt_id=aid, code=grant['code'], code_verifier=VERIFIER)


def test_rollback_revokes_and_preserves_revocation(device, database):
    current = device.exchange(**issue(device))
    with psycopg.connect(database[1]) as conn:
        conn.execute((SQL / 'rollback/400_desktop_sessions_rollback.sql').read_text())
        conn.execute((SQL / '400_desktop_sessions.sql').read_text())
    with pytest.raises(Denied):
        device.access(current['access_token'], ORG)


def test_only_owner_can_observe_cancelled_or_expired(device, database):
    for outcome in ('expired', 'cancelled'):
        started = device.start(**(START | dict(org_id=ORG)))
        aid, secret = started['attempt_id'], started['attempt_secret']
        if outcome == 'cancelled':
            device.cancel(aid, secret)
        else:
            import hashlib
            with psycopg.connect(database[1]) as conn:
                conn.execute('UPDATE desktop_attempts SET expires_at=now() WHERE attempt_hash=%s',
                             (hashlib.sha256(aid.encode()).hexdigest(),))
        with pytest.raises(Denied):
            device.result(aid, secret + 'bad')
        assert device.result(aid, secret) == {'status': outcome}


def test_expiry_report_is_aggregate_and_preserves_history(device, database):
    before = device.expired_counts()
    tokens = device.exchange(**issue(device))
    device.refresh(tokens['refresh_token'])
    assert device.expired_counts() == before
    with psycopg.connect(database[1]) as conn:
        conn.execute("""UPDATE desktop_sessions SET access_until=now(), expires_at=now()
                        WHERE session_id=%s""", (tokens['access_token'].split('.')[1],))
    expected = dict(before, sessions=before['sessions']+1, spent_pairs=before['spent_pairs']+1)
    assert device.expired_counts() == expected
    assert device.expired_counts() == expected
