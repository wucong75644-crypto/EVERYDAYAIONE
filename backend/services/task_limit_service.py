"""
任务限制服务

基于 Redis SET 的任务并发限制：
- 全局任务限制（默认15个）
- 单对话任务限制（默认15个，与全局共享）
- 主图详情图片使用单独配置的150额度，沿用相同槽位身份与释放机制

使用 SET 存储活跃 slot_id，替代 INCR/DECR 计数器：
- 幂等：重复 release 不会变负数
- 可审计：能看到哪些 slot 在占用
- 可自愈：超时清理时直接 SREM
"""

import uuid
from typing import Optional

from redis.asyncio import Redis
from loguru import logger

from core.config import settings
from core.exceptions import TaskQueueFullError

# SET key 过期时间（秒），兜底防止永久残留
# 30 分钟：image/chat 任务上限 10min，video 上限 30min；
# 每次 acquire 都会 EXPIRE 重置，正常运行不会触发兜底
_SET_TTL = 1800


# A killed desktop SSE worker cannot run its ASGI finally. Expire those
# individual slots even when image polls keep the shared employee SET alive.
_DESKTOP_CHAT_TTL = 180
_PRUNE_CHAT = """
local now = tonumber(redis.call('TIME')[1])
local expired = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', now)
for _, id in ipairs(expired) do
    redis.call('SREM', KEYS[1], id)
    redis.call('SREM', KEYS[4], id)
    redis.call('ZREM', KEYS[3], id)
end
"""


class TaskLimitService:
    """任务限制服务（基于 Redis SET）"""

    def __init__(self, redis_client: Redis):
        self.redis = redis_client
        self.global_limit = settings.rate_limit_global_tasks
        self.conversation_limit = settings.rate_limit_conversation_tasks
        self.detail_image_limit = settings.detail_page_image_concurrency

    @staticmethod
    def _org_prefix(org_id: str | None) -> str:
        return org_id if org_id else "personal"

    def _global_key(self, user_id: str, org_id: str | None = None) -> str:
        """全局活跃任务 SET 键"""
        return f"task:active:{self._org_prefix(org_id)}:{user_id}"

    def _conversation_key(
        self, user_id: str, conversation_id: str, org_id: str | None = None
    ) -> str:
        """单对话活跃任务 SET 键"""
        return f"task:conv_active:{self._org_prefix(org_id)}:{user_id}:{conversation_id}"

    def _slot_keys(self, user_id, conversation_id, org_id):
        global_key = self._global_key(user_id, org_id)
        return (global_key, self._conversation_key(user_id, conversation_id, org_id),
                'xl:lease:' + global_key, self._conversation_key(user_id, 'desktop-chat', org_id))

    async def renew_desktop_chat(self, user_id, conversation_id, org_id, slot_id):
        script = """
        if redis.call('ZSCORE', KEYS[3], ARGV[1]) and
           redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 1 then
            redis.call('ZADD', KEYS[3], tonumber(redis.call('TIME')[1])+ARGV[2], ARGV[1])
            for i=1,3 do redis.call('EXPIRE', KEYS[i], ARGV[3]) end
            return 1
        end
        return 0
        """
        return await self.redis.eval(script, 4, *self._slot_keys(user_id, conversation_id, org_id),
                                     slot_id, _DESKTOP_CHAT_TTL, _SET_TTL)

    async def acquire_image_slot(
        self, user_id: str, conversation_id: str, task_id: str,
        org_id: str | None = None,
        *, detail_project: bool = False, required_slots: tuple[str, ...] = (),
    ) -> str:
        """Atomic, fail-closed media acquisition; never borrow a chat slot.

        The persistent local image task ID is the independent slot identity.
        All task types use this atomic acquisition; Redis errors fail closed.
        """
        script = _PRUNE_CHAT + """
        for i = 6, #ARGV do
            if redis.call('SISMEMBER', KEYS[1], ARGV[i]) == 0 then return 1 end
        end
        if redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 1 and
           redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 1 then
            redis.call('EXPIRE', KEYS[1], ARGV[4])
            redis.call('EXPIRE', KEYS[2], ARGV[4])
            return 0
        end
        local global_count = redis.call('SCARD', KEYS[1])
        local conv_count = redis.call('SCARD', KEYS[2])
        local adds_global = 1 - redis.call('SISMEMBER', KEYS[1], ARGV[1])
        local adds_conv = 1 - redis.call('SISMEMBER', KEYS[2], ARGV[1])
        if global_count + adds_global > tonumber(ARGV[2]) then return 1 end
        if conv_count + adds_conv > tonumber(ARGV[3]) then return 2 end
        if KEYS[2] == KEYS[4] then
            redis.call('ZADD', KEYS[3], now + ARGV[5], ARGV[1])
            redis.call('EXPIRE', KEYS[3], ARGV[4])
        end
        redis.call('SADD', KEYS[1], ARGV[1])
        redis.call('SADD', KEYS[2], ARGV[1])
        redis.call('EXPIRE', KEYS[1], ARGV[4])
        redis.call('EXPIRE', KEYS[2], ARGV[4])
        return 0
        """
        global_limit = self.detail_image_limit if detail_project else self.global_limit
        conversation_limit = self.detail_image_limit if detail_project else self.conversation_limit
        result = await self.redis.eval(script, 4,
            *self._slot_keys(user_id, conversation_id, org_id),
            task_id, global_limit, conversation_limit, _SET_TTL, _DESKTOP_CHAT_TTL, *required_slots)
        if result:
            global_scope = result == 1
            limit = global_limit if global_scope else conversation_limit
            raise TaskQueueFullError(current_count=limit, max_count=limit,
                scope="global" if global_scope else "conversation")
        return task_id

    async def check_and_acquire(
        self,
        user_id: str,
        conversation_id: str,
        org_id: str | None = None,
    ) -> str:
        """
        检查限制并获取槽位

        Returns:
            slot_id: 槽位标识（调用方需保存，release 时传入）

        Raises:
            TaskQueueFullError: 超过限制时抛出
        """
        slot_id = str(uuid.uuid4())
        return await self.acquire_image_slot(user_id, conversation_id, slot_id, org_id)

    async def release(
        self,
        user_id: str,
        conversation_id: str,
        org_id: str | None = None,
        slot_id: str | None = None,
        *, strict: bool = False,
    ) -> None:
        """
        释放槽位

        Args:
            user_id: 用户ID
            conversation_id: 对话ID
            org_id: 企业ID（散客为None）
            slot_id: 槽位标识（acquire 时返回的）
        """
        if not slot_id:
            logger.debug("release called without slot_id, skipping")
            return

        try:
            global_key = self._global_key(user_id, org_id)
            conv_key = self._conversation_key(user_id, conversation_id, org_id)

            async with self.redis.pipeline() as pipe:
                await pipe.srem(global_key, slot_id)
                await pipe.srem(conv_key, slot_id)
                if conversation_id == 'desktop-chat':
                    await pipe.zrem('xl:lease:' + global_key, slot_id)
                await pipe.execute()

            logger.debug(
                f"释放任务槽位 | user_id={user_id} | "
                f"conversation_id={conversation_id} | slot_id={slot_id}"
            )
        except Exception as e:
            if strict:
                raise
            logger.warning(f"释放任务槽位失败，忽略 | slot_id={slot_id} | error={e}")

    async def get_active_count(
        self,
        user_id: str,
        conversation_id: Optional[str] = None,
        org_id: str | None = None,
    ) -> dict:
        """获取活跃任务数量"""
        await self.redis.eval(_PRUNE_CHAT + 'return 0', 4,
                              *self._slot_keys(user_id, conversation_id or 'desktop-chat', org_id))
        global_count = await self.redis.scard(self._global_key(user_id, org_id))

        conv_count = 0
        if conversation_id:
            conv_count = await self.redis.scard(
                self._conversation_key(user_id, conversation_id, org_id)
            )

        return {
            "global": global_count,
            "global_limit": self.global_limit,
            "conversation": conv_count,
            "conversation_limit": self.conversation_limit,
        }

    async def can_start_task(
        self,
        user_id: str,
        conversation_id: str,
        org_id: str | None = None,
    ) -> bool:
        """检查是否可以启动新任务（不抛异常）"""
        try:
            counts = await self.get_active_count(user_id, conversation_id, org_id)
            return (
                counts["global"] < self.global_limit
                and counts["conversation"] < self.conversation_limit
            )
        except Exception as e:
            logger.error(f"检查任务限制失败 | error={e}")
            return True


def extract_slot_id(task: dict) -> str | None:
    """从 task 的 request_params 中提取 _task_slot_id（公共函数，多处释放路径复用）"""
    import json
    params = task.get("request_params") or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (json.JSONDecodeError, TypeError):
            return None
    return params.get("_task_slot_id")


async def release_task_slot(task: dict) -> None:
    """从 task 提取 slot_id 并释放槽位（公共函数，多处释放路径复用）"""
    slot_id = extract_slot_id(task)
    if not slot_id:
        return
    try:
        from api.deps import get_task_limit_service
        service = await get_task_limit_service()
        if service:
            await service.release(
                task["user_id"],
                task["conversation_id"],
                org_id=task.get("org_id"),
                slot_id=slot_id,
            )
    except Exception as e:
        logger.debug(f"Task slot release skipped | slot_id={slot_id} | error={e}")
