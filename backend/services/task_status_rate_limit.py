"""Authenticated status-read budget; shared across workers, separate from generation."""
from fastapi import HTTPException
from loguru import logger
from core.redis import RedisClient

# Five foreground tabs at 15s = 20/minute; allow reconnect/startup bursts.
STATUS_READ_LIMIT = 60
WINDOW_SECONDS = 60
_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end
return {count, redis.call('PTTL', KEYS[1])}
"""


async def enforce_task_status_limit(user_id: str, org_id: str | None) -> None:
    key = f"rate:task-status:{user_id}:{org_id or 'personal'}"
    try:
        client = await RedisClient.get_client()
        count, remaining_ms = await client.eval(_SCRIPT, 1, key, WINDOW_SECONDS * 1000)
    except Exception as exc:
        logger.warning("Task status rate-limit storage unavailable | error_type={}", type(exc).__name__)
        raise HTTPException(status_code=503, detail={
            "code": "TASK_STATUS_UNAVAILABLE", "message": "任务状态服务暂不可用"
        }, headers={"Retry-After": "5"}) from exc
    if count > STATUS_READ_LIMIT:
        retry_after = max(1, (remaining_ms + 999) // 1000)
        raise HTTPException(status_code=429, detail={
            "code": "TASK_STATUS_RATE_LIMITED", "message": "任务状态查询需要稍后重试",
            "retry_after": retry_after,
        }, headers={"Retry-After": str(retry_after)})
