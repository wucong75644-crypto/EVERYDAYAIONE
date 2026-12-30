"""一次性 WebSocket 握手 ticket。

长期 access token 不应出现在 WebSocket URL 中。ticket 只在 Redis 中保存很短时间，
并且在首次消费时原子删除，即使被记录到 URL 日志中也不能作为长期凭证重放。
"""

from __future__ import annotations

import json
import secrets
from typing import Any, Optional

from core.redis import get_redis

WS_TICKET_PREFIX = "auth:ws-ticket:"
WS_TICKET_TTL_SECONDS = 60
DESKTOP_PREFIX = 'xl.'
_DESKTOP_STORE = 'xl:desktop:ws-ticket:'


async def issue_ws_ticket(user_id: str, org_id: Optional[str] = None) -> str:
    """为已认证用户签发一次性 WebSocket ticket。"""
    return await _issue({"user_id": str(user_id), "org_id": org_id}, WS_TICKET_PREFIX)


async def issue_desktop_ticket(user_id, org_id, session_id, access_hash):
    # Older website workers must fail closed even during a rolling deployment.
    return DESKTOP_PREFIX + await _issue(dict(
        user_id=str(user_id), org_id=str(org_id), session_id=session_id, access_hash=access_hash,
    ), _DESKTOP_STORE)


async def _issue(payload, prefix):
    redis = await get_redis()
    if redis is None:
        raise RuntimeError("Redis 不可用，无法创建 WebSocket ticket")

    ticket = secrets.token_urlsafe(32)
    value = json.dumps(
        payload,
        separators=(",", ":"),
    )
    stored = await redis.set(
        f"{prefix}{ticket}",
        value,
        ex=WS_TICKET_TTL_SECONDS,
        nx=True,
    )
    if not stored:
        raise RuntimeError("WebSocket ticket 创建失败")
    return ticket


async def consume_ws_ticket(ticket: str) -> Optional[dict[str, Any]]:
    """原子消费 WebSocket ticket，返回用户与组织上下文。"""
    return await _consume(ticket, WS_TICKET_PREFIX)


async def consume_desktop_ticket(ticket):
    if not ticket.startswith(DESKTOP_PREFIX):
        return None
    return await _consume(ticket[len(DESKTOP_PREFIX):], _DESKTOP_STORE)


async def _consume(ticket, prefix):
    if not ticket or len(ticket) > 256:
        return None

    redis = await get_redis()
    if redis is None:
        raise RuntimeError("Redis 不可用，无法验证 WebSocket ticket")

    value = await redis.getdel(f"{prefix}{ticket}")
    if not value:
        return None

    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return None

    user_id = payload.get("user_id") if isinstance(payload, dict) else None
    if not user_id:
        return None
    if prefix == _DESKTOP_STORE:
        if all(isinstance(payload.get(k), str) and payload[k]
               for k in ('user_id', 'org_id', 'session_id', 'access_hash')):
            return payload
        return None
    return {
        "user_id": str(user_id),
        "org_id": payload.get("org_id"),
    }
