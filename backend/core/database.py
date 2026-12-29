"""
数据库客户端

提供 PostgreSQL（LocalDB）和 Redis 客户端的初始化和获取方法。
"""

import ssl
from typing import Optional

import certifi
import redis
from loguru import logger

from core.config import get_settings


_redis_client: Optional[redis.Redis] = None
_local_db_client = None
_async_db_client = None


def get_redis_client() -> redis.Redis:
    """获取 Redis 客户端（单例模式）"""
    global _redis_client
    if _redis_client is None:
        settings = get_settings()

        connection_kwargs = {
            "decode_responses": True,
        }

        if settings.redis_ssl:
            connection_kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED
            connection_kwargs["ssl_ca_certs"] = certifi.where()

        _redis_client = redis.from_url(
            settings.redis_url,
            **connection_kwargs,
        )
        logger.info(
            f"Redis client initialized | host={settings.redis_host} | "
            f"ssl={settings.redis_ssl}"
        )
    return _redis_client


def get_db():
    """获取数据库客户端（单例模式，LocalDBClient）"""
    from core.release_gate import pool_lease
    lease = pool_lease()
    if lease is not None:
        return _managed_client(lease, _local_db_client)
    return _local_singleton()


def _managed_client(lease, client):
    # No request (including a deferred callback) can race warmup or replace
    # a closed singleton. Only the generation's startup owns pool creation.
    if lease.revoked.is_set() or lease.stop.is_set():
        raise RuntimeError("managed database unavailable")
    if not lease.pool_ready or client is None:
        raise RuntimeError("managed database warming")
    return client


def _local_singleton():
    global _local_db_client
    if _local_db_client is None:
        from core.local_db import LocalDBClient
        settings = get_settings()
        _local_db_client = LocalDBClient(
            settings.database_url,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
        )
        logger.info("数据库连接池已创建 | LocalDB")
    return _local_db_client


async def get_async_db():
    """获取异步数据库客户端（单例模式，AsyncLocalDBClient）

    必须在 async 上下文中调用。首次调用会创建连接池并 open。
    """
    from core.release_gate import pool_lease
    lease = pool_lease()
    if lease is not None:
        return _managed_client(lease, _async_db_client)
    return await _async_singleton()


async def _async_singleton():
    global _async_db_client
    if _async_db_client is None:
        from core.local_db import AsyncLocalDBClient
        settings = get_settings()
        _async_db_client = AsyncLocalDBClient(
            settings.database_url,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
        )
        await _async_db_client.open()
        logger.info("异步数据库连接池已创建 | AsyncLocalDB")
    return _async_db_client


def active_async_peer(db):
    """Only pair the application's plain singleton with its already open peer.

    Scoped clients, transaction cursors and injected databases own their identity.
    Never unwrap them or silently start another pool.
    """
    if db is not None and db is _local_db_client:
        return _async_db_client
    return None


async def close_async_db() -> None:
    """关闭异步数据库连接池（应用关闭时调用）"""
    global _async_db_client
    if _async_db_client is not None:
        await _async_db_client.close()
        _async_db_client = None


async def prepare_release_pool(role):
    """Warm the business singleton in this process before any normal startup."""
    import asyncio
    from core.release_gate import MANAGED_ROLES
    if role not in MANAGED_ROLES:
        raise RuntimeError("unexpected pool owner")
    if _local_db_client is not None or _async_db_client is not None:
        raise RuntimeError("database initialized before release binding")
    # All four processes use both singletons. The actor dispatches synchronous
    # tools even though its conversation runtime starts on the async client.
    db = _local_singleton()
    await asyncio.to_thread(_wait_sync_pool, db.pool)
    peer = await _async_singleton()
    await peer.pool.wait(timeout=20)
    async with peer.pool.connection(timeout=10):
        pass


def _wait_sync_pool(pool):
    pool.wait(timeout=20)
    with pool.connection(timeout=10):
        pass


async def close_release_pools():
    """Cancel a partial startup and remove both references before rebinding."""
    import asyncio
    global _local_db_client, _async_db_client
    local, peer = _local_db_client, _async_db_client
    _local_db_client = _async_db_client = None
    try:
        if peer is not None:
            await peer.close()
    finally:
        if local is not None:
            await asyncio.to_thread(local.close)
