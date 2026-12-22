"""Disposable Unix-socket PostgreSQL. No application DSN, data or model calls."""
import asyncio
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from config.default_classification_rules import DEFAULT_ORDER_RULES
from core import database
from core.local_db import AsyncLocalDBClient, LocalDBClient
from services.kuaimai.order_classifier import OrderClassifier
from services.kuaimai.erp_unified_query import UnifiedQueryEngine
from tests.test_erp_order_scope import BASE


@pytest.fixture(scope='module')
def order_db(chat_image_postgres_socket):
    dsn = psycopg.conninfo.make_conninfo(host=chat_image_postgres_socket, dbname='postgres')
    with psycopg.connect(dsn, autocommit=True) as admin:
        assert admin.execute('SELECT inet_server_addr() IS NULL').fetchone()[0]
        admin.execute((Path(__file__).parents[1] / 'migrations/082_classification_rules.sql').read_text())
        admin.execute("""
            CREATE SEQUENCE init_count;
            CREATE FUNCTION delay_seed() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM nextval('init_count');
                PERFORM pg_sleep(.42);
                RETURN NEW;
            END $$;
            CREATE TRIGGER slow_seed BEFORE INSERT ON erp_classification_rules
                FOR EACH ROW WHEN (NEW.enabled AND NEW.shop_id IS NULL)
                EXECUTE FUNCTION delay_seed();
            CREATE FUNCTION erp_order_stats_grouped(
                p_org_id uuid, p_start timestamptz, p_end timestamptz, p_time_col varchar,
                p_filters jsonb, p_group_by varchar, p_time_granularity varchar DEFAULT NULL
            ) RETURNS jsonb LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_sleep(.42);
                RETURN jsonb_build_array(jsonb_build_object(
                    'period','2026-10-15','order_type','0','order_status','FINISHED',
                    'is_scalping',0,'doc_count',11,'total_qty',21,'total_amount',88));
            END $$;
        """)
        yield dsn, admin


@pytest.fixture
async def pools(order_db, monkeypatch):
    dsn, admin = order_db
    sync = LocalDBClient(dsn, min_size=1, max_size=2)
    peer = AsyncLocalDBClient(dsn, min_size=1, max_size=2)
    monkeypatch.setattr(database, '_local_db_client', sync)
    monkeypatch.setattr(database, '_async_db_client', peer)
    monkeypatch.setattr(OrderClassifier, '_cache', {})
    await peer.open()
    try:
        await peer.pool.wait(timeout=3)
        yield sync, peer, admin
        stats = peer.pool.get_stats()
        assert stats['requests_waiting'] == 0
        assert stats['pool_available'] == stats['pool_size']
    finally:
        await peer.close()
        sync.close()


def existing_rules(admin, org):
    admin.execute("""
        INSERT INTO erp_classification_rules(org_id,shop_id,doc_type,rule_name,conditions,enabled)
        VALUES (%s,NULL,'order','inactive','[]',false), (%s,%s,'order','shop','[]',true)
    """, (org, org, uuid4()))


def names(admin, org):
    return {row[0] for row in admin.execute(
        "SELECT rule_name FROM erp_classification_rules WHERE org_id=%s", (org,))}


def inserts(admin):
    return admin.execute('SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM init_count').fetchone()[0]


async def wait_until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(.01)


async def test_cold_start_once_and_legacy_cleanup(pools):
    sync, peer, admin = pools
    org, other = str(uuid4()), str(uuid4())
    existing_rules(admin, org)
    existing_rules(admin, other)
    start = inserts(admin)
    jobs = [asyncio.create_task(OrderClassifier.load_for_stats(sync, org)) for _ in range(4)]
    await wait_until(lambda: inserts(admin) > start)
    assert not any(job.done() for job in jobs)
    assert names(admin, org) == {'inactive', 'shop'}
    with pytest.raises(RuntimeError, match='正在初始化'):
        OrderClassifier.for_org(sync, org)
    legacy = await UnifiedQueryEngine(sync, org).execute(
        'order', 'summary', BASE, query_type='summary')
    assert legacy.data[0]['valid_orders'] == legacy.data[0]['total_orders'] == 11
    classifiers = await asyncio.gather(*jobs)
    assert inserts(admin) - start == len(DEFAULT_ORDER_RULES)
    expected = {rule['rule_name'] for rule in DEFAULT_ORDER_RULES}
    assert all({r['rule_name'] for r in c.rules} == expected for c in classifiers)
    # Existing policy clears even inactive/shop rows. Keep this risk explicit.
    assert names(admin, org) == expected
    assert names(admin, other) == {'inactive', 'shop'}


@pytest.mark.parametrize('action', ['cancel', 'invalidate'])
async def test_partial_seed_is_rolled_back(pools, action):
    sync, peer, admin = pools
    org = str(uuid4())
    existing_rules(admin, org)
    start = inserts(admin)
    task = asyncio.create_task(OrderClassifier.load_for_stats(sync, org))
    await wait_until(lambda: inserts(admin) >= start + 2)
    if action == 'cancel':
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        OrderClassifier.invalidate_cache(org)
        with pytest.raises(RuntimeError, match='失效'):
            await task
    assert names(admin, org) == {'inactive', 'shop'}
    assert org not in OrderClassifier._cache


async def test_pressure_cancellation_and_trend(pools):
    sync, peer, admin = pools
    org = str(uuid4())
    OrderClassifier._cache[org] = (DEFAULT_ORDER_RULES, float('inf'))

    async def trend():
        return await UnifiedQueryEngine(sync, org).execute(
            'order', 'summary', BASE, order_scope='valid', query_type='trend')

    async with peer.pool.connection(), peer.pool.connection():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(trend(), .08)
        assert peer.pool.get_stats()['pool_available'] == 0
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(trend(), .1)
    job = asyncio.create_task(trend())
    await asyncio.sleep(.1)
    assert not job.done()
    async with peer.pool.connection(timeout=.2) as conn:
        assert (await (await conn.execute('SELECT 1 AS ok')).fetchone())['ok'] == 1
    assert (await job).data[0]['order_count'] == 11
