"""
WebSocket 连接管理器（分布式版）

支持多 Worker 进程间通过 Redis Pub/Sub 投递 WebSocket 消息。

架构：
- 每个 Worker 维护本地连接池和任务订阅
- 发送消息时：本地投递 + Redis Publish
- 每个 Worker 监听 Redis Channel，收到后投递给本地连接
- 通过 worker_id 过滤自身消息，避免重复投递
"""

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from fastapi import WebSocket
from loguru import logger

from services.cancel_gate import CancelManager
from services.websocket_redis import RedisPubSubMixin, is_pause_terminal_delivery


def active_task_identity(db, user_id: str, org_id: str | None) -> bool:
    """One fresh check per recipient scope. Reuse an existing transaction's locks."""
    from contextlib import nullcontext
    from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient

    if not user_id or org_id == "":
        return False
    try:
        scope = DatabaseScope(user_id, org_id, DatabaseAccessKind.RUNTIME)
        if isinstance(db, ScopedDatabaseClient) and db.scope != scope:
            return False
        database = ScopedDatabaseClient(db, scope)
        with (nullcontext(database) if database._cursor is not None else database.transaction()) as tx:
            tx._cursor.execute("""
                SELECT 1 FROM users u
                WHERE u.id = %(user)s AND u.status = 'active' AND (
                    %(org)s::uuid IS NULL OR EXISTS (
                        SELECT 1 FROM org_members m JOIN organizations o ON o.id=m.org_id
                        WHERE m.user_id=u.id AND m.org_id=%(org)s::uuid
                            AND m.status='active' AND o.status='active'
                        FOR SHARE OF m, o
                    )
                ) FOR SHARE OF u
            """, {"user": user_id, "org": org_id})
            return tx._cursor.fetchone() is not None
    except Exception as error:
        logger.warning("WS delivery scope unavailable | error={}", type(error).__name__)
        return False


def _can_deliver_task(user_id, org_id):
    from core.database import get_db
    try:
        return active_task_identity(get_db(), user_id, org_id)
    except Exception:
        return False


# === 配置常量 ===

HEARTBEAT_INTERVAL = 30
HEARTBEAT_TIMEOUT = 60
MAX_CONNECTIONS_PER_USER = 5
CONNECTION_CLEANUP_INTERVAL = 300


@dataclass
class Connection:
    """单个 WebSocket 连接"""
    websocket: WebSocket
    user_id: str
    conn_id: str
    org_id: str | None = None
    connected_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    subscribed_tasks: Set[str] = field(default_factory=set)


@dataclass
class PendingToolConfirmation:
    event: asyncio.Event
    actor_user_id: str | None
    task_id: str | None
    conversation_id: str | None
    deadline: float
    org_id: str | None = None
    expires_at: str | None = None
    approved: bool | None = None


class WebSocketManager(RedisPubSubMixin):
    """
    WebSocket 连接管理器（分布式版）

    支持 uvicorn --workers N 多进程部署。
    通过 Redis Pub/Sub 实现跨进程消息投递。
    Redis 不可用时自动降级为本地投递（单进程模式）。
    """

    def __init__(self):
        # 本地连接管理
        self._connections: Dict[str, Dict[str, Connection]] = {}
        self._task_subscribers: Dict[str, Set[str]] = {}
        self._conn_index: Dict[str, Connection] = {}
        self._lock = asyncio.Lock()

        # Server-owned binding; a client cannot remove its actor/scope checks.
        self._pending_confirms: Dict[str, PendingToolConfirmation] = {}

        # 用户打断机制（Steer）
        # key = task_id → Event（打断信号）
        self._steer_signals: Dict[str, asyncio.Event] = {}
        # key = task_id → str（打断消息内容）
        self._steer_messages: Dict[str, str] = {}

        # 用户取消机制（Cancel）— 整合 asyncio.Event 信号 + WS 闸门
        # 详见 docs/document/TECH_用户中断与恢复机制.md §13.2 / §四.5
        self._cancel = CancelManager()

        # Redis Pub/Sub
        self._worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._init_redis_state()

    # ================================================================
    # 连接管理
    # ================================================================

    async def connect(
        self,
        websocket: WebSocket,
        user_id: str,
        conn_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> str:
        """注册新连接"""
        await websocket.accept()

        if not conn_id:
            conn_id = str(uuid.uuid4())

        connection = Connection(
            websocket=websocket,
            user_id=user_id,
            conn_id=conn_id,
            org_id=org_id,
        )

        async with self._lock:
            if user_id in self._connections:
                if len(self._connections[user_id]) >= MAX_CONNECTIONS_PER_USER:
                    oldest_conn_id = min(
                        self._connections[user_id].keys(),
                        key=lambda cid: self._connections[user_id][cid].connected_at
                    )
                    await self._force_disconnect(oldest_conn_id)
                    logger.warning(
                        f"Max connections exceeded, closing oldest | "
                        f"user={user_id} | closed={oldest_conn_id}"
                    )

            if user_id not in self._connections:
                self._connections[user_id] = {}
            self._connections[user_id][conn_id] = connection
            self._conn_index[conn_id] = connection

        logger.info(f"WebSocket connected | user={user_id} | conn={conn_id}")
        return conn_id

    def _remove_connection(self, conn_id: str) -> Optional[Connection]:
        """从索引中移除连接并清理订阅关系（不获取锁，由调用方保证线程安全）"""
        connection = self._conn_index.pop(conn_id, None)
        if not connection:
            return None

        user_id = connection.user_id
        if user_id in self._connections:
            self._connections[user_id].pop(conn_id, None)
            if not self._connections[user_id]:
                del self._connections[user_id]

        for task_id in list(connection.subscribed_tasks):
            if task_id in self._task_subscribers:
                self._task_subscribers[task_id].discard(conn_id)
                if not self._task_subscribers[task_id]:
                    del self._task_subscribers[task_id]

        return connection

    async def _force_disconnect(self, conn_id: str):
        """强制断开连接（不获取锁，由调用方确保线程安全）"""
        connection = self._remove_connection(conn_id)
        if connection:
            try:
                await connection.websocket.close(
                    code=1000, reason="Connection replaced"
                )
            except Exception:
                pass

    async def disconnect(self, conn_id: str):
        """断开连接"""
        async with self._lock:
            connection = self._remove_connection(conn_id)

        if connection:
            logger.info(
                f"WebSocket disconnected | user={connection.user_id} | "
                f"conn={conn_id}"
            )

    async def subscribe_task(self, conn_id: str, task_id: str) -> bool:
        """订阅任务"""
        async with self._lock:
            connection = self._conn_index.get(conn_id)
            if not connection:
                return False

            if task_id not in self._task_subscribers:
                self._task_subscribers[task_id] = set()
            self._task_subscribers[task_id].add(conn_id)
            connection.subscribed_tasks.add(task_id)

            return True

    async def unsubscribe_task(self, conn_id: str, task_id: str):
        """取消订阅任务"""
        async with self._lock:
            connection = self._conn_index.get(conn_id)
            if connection:
                connection.subscribed_tasks.discard(task_id)

            if task_id in self._task_subscribers:
                self._task_subscribers[task_id].discard(conn_id)
                if not self._task_subscribers[task_id]:
                    del self._task_subscribers[task_id]

    # ================================================================
    # 消息发送（本地投递 + Redis 跨进程投递）
    # ================================================================

    async def send_to_connection(
        self, conn_id: str, message: Dict[str, Any]
    ) -> bool:
        """发送消息到指定连接，返回是否成功"""
        connection = self._conn_index.get(conn_id)
        if not connection:
            return False

        try:
            await connection.websocket.send_json(message)
            return True
        except Exception as e:
            logger.warning(f"Send failed | conn={conn_id} | error={e}")
            await self.disconnect(conn_id)
            return False

    async def send_to_user(
        self, user_id: str, message: Dict[str, Any],
        org_id: str | None = None,
    ):
        """发送消息到用户的连接（按 org 过滤，本地 + 跨进程）

        Args:
            org_id: 传入时只发给该 org 的连接；None 时发给所有连接（向后兼容）
        """
        connections = self._connections.get(user_id, {})

        logger.debug(
            f"send_to_user | user={user_id} | org={org_id} | "
            f"msg_type={message.get('type')} | "
            f"local_connections={len(connections)}"
        )

        for conn_id, conn in list(connections.items()):
            if org_id is not None and getattr(conn, "org_id", None) != org_id:
                continue
            await self.send_to_connection(conn_id, message)

        await self._publish("user", user_id, message, org_id=org_id)

    async def _deliver_task(self, task_id, user_id, org_id, message, *, subscribed_only=False):
        """Subscriptions are routing hints only. Recheck once per recipient scope and frame."""
        connections = self._connections.get(user_id, {})
        eligible = {
            key: connection for key, connection in connections.items()
            if connection.user_id == user_id and connection.org_id == org_id
        }
        subscribed = self._task_subscribers.get(task_id, set()).intersection(eligible)
        recipients = subscribed if subscribed_only or subscribed else list(eligible)
        if not recipients or not await asyncio.to_thread(_can_deliver_task, user_id, org_id):
            return 0
        delivered = 0
        for conn_id in recipients:
            if self.is_in_cancelled_gate(task_id, org_id) and not is_pause_terminal_delivery(message):
                break
            if self._conn_index.get(conn_id) is eligible[conn_id]:
                delivered += int(bool(await self.send_to_connection(conn_id, message)))
        return delivered

    async def send_to_task_subscribers(
        self, task_id: str, message: Dict[str, Any], org_id: str | None,
        *, user_id: str | None = None,
    ) -> int:
        """Never infer ownership from a client-selected subscription."""
        if not user_id or (self.is_in_cancelled_gate(task_id, org_id) and not is_pause_terminal_delivery(message)):
            return 0
        count = await self._deliver_task(task_id, user_id, org_id, message, subscribed_only=True)
        if not self.is_in_cancelled_gate(task_id, org_id) or is_pause_terminal_delivery(message):
            await self._publish("task", task_id, message, org_id=org_id, task_id=task_id, user_id=user_id)
        return count

    async def send_to_task_or_user(
        self, task_id: str, user_id: str, message: Dict[str, Any], org_id: str | None,
    ) -> None:
        """A personal task requires explicit None. Deliver only to that owner in that scope."""
        if not task_id or not user_id:
            return
        if self.is_in_cancelled_gate(task_id, org_id) and not is_pause_terminal_delivery(message):
            return
        await self._deliver_task(task_id, user_id, org_id, message)
        if not self.is_in_cancelled_gate(task_id, org_id) or is_pause_terminal_delivery(message):
            await self._publish("user", user_id, message, org_id=org_id, task_id=task_id)

    async def broadcast_all(self, message: Dict[str, Any], org_id: str | None = None):
        """广播消息到所有连接（本地 + 跨进程）

        Args:
            message: 消息数据
            org_id: 指定企业ID时只发给该企业的连接，None则发给所有
        """
        for conn_id, conn in list(self._conn_index.items()):
            if org_id is not None and conn.org_id != org_id:
                continue
            await self.send_to_connection(conn_id, message)

        await self._publish("broadcast", "", message, org_id=org_id)

    # ================================================================
    # 工具确认等待（Phase 3 B5）
    # ================================================================

    async def wait_for_confirm(
        self, tool_call_id: str, timeout: float = 60.0,
        *, task_id: str | None = None,
        conversation_id: str | None = None,
        actor_user_id: str | None = None,
        org_id: str | None = None,
        expires_at: str | None = None,
        raise_on_timeout: bool = False,
    ) -> bool:
        """One live, non-Actor waiter. Bind its lifetime to the published deadline."""
        if tool_call_id in self._pending_confirms:
            raise ValueError("confirmation_already_pending")
        if expires_at is not None:
            timeout = min(timeout, datetime.fromisoformat(expires_at).timestamp() - time.time())
        pending = PendingToolConfirmation(
            asyncio.Event(), actor_user_id, task_id, conversation_id,
            time.monotonic() + timeout, org_id, expires_at,
        )
        self._pending_confirms[tool_call_id] = pending
        try:
            await asyncio.wait_for(pending.event.wait(), timeout=timeout)
            return pending.approved is True
        except asyncio.TimeoutError:
            if raise_on_timeout:
                raise
            return False
        finally:
            self._pending_confirms.pop(tool_call_id, None)

    def confirmation_scope(
        self, tool_call_id: str, *, actor_user_id: str,
        task_id: str | None, conversation_id: str | None,
        org_id: str | None = None,
    ) -> tuple[str, str] | None:
        """Old clients may omit fields only when a fully bound local waiter exists."""
        pending = self._pending_confirms.get(tool_call_id)
        if pending is None:
            return None
        if (not pending.actor_user_id or not pending.task_id or not pending.conversation_id
                or pending.actor_user_id != actor_user_id or pending.org_id != org_id
                or ((not task_id or not conversation_id) and time.monotonic() >= pending.deadline)
                or (task_id is not None and task_id != pending.task_id)
                or (conversation_id is not None and conversation_id != pending.conversation_id)):
            raise ValueError("confirmation_scope_invalid")
        return pending.task_id, pending.conversation_id

    def local_confirmation_receipt(
        self, tool_call_id: str, approved: bool | None, *,
        task_id: str, conversation_id: str, actor_user_id: str, org_id: str | None,
    ) -> dict:
        """Read or settle a verified legacy scope without yielding between checks."""
        scope = dict(task_id=task_id, conversation_id=conversation_id,
                     actor_user_id=actor_user_id, org_id=org_id)
        if self.confirmation_scope(tool_call_id, **scope) is None:
            return {"status": "unconfirmed"}
        pending = self._pending_confirms[tool_call_id]
        result = {"expires_at": pending.expires_at} if pending.expires_at else {}
        if pending.approved is None:
            if time.monotonic() >= pending.deadline:
                return {**result, "status": "expired"}
            if approved is None:
                return {**result, "status": "pending"}
            if not self.resolve_confirm(tool_call_id, approved, **scope):
                return {"status": "unconfirmed"}
        conflict = approved is not None and approved is not pending.approved
        return {**result, "status": "conflict" if conflict else "recorded",
                "approved": pending.approved}

    def resolve_confirm(
        self, tool_call_id: str, approved: bool, *,
        task_id: str | None = None, conversation_id: str | None = None,
        actor_user_id: str | None = None, org_id: str | None = None,
    ) -> bool:
        """First valid response wins. Missing scope never disables a binding."""
        pending = self._pending_confirms.get(tool_call_id)
        if pending is None or type(approved) is not bool or time.monotonic() >= pending.deadline:
            return False
        if (pending.actor_user_id != actor_user_id or pending.task_id != task_id
                or pending.conversation_id != conversation_id or pending.org_id != org_id):
            return False
        # Unbound calls remain an in-process compatibility API only.
        if pending.approved is not None:
            return pending.approved is approved
        pending.approved = approved
        pending.event.set()
        return True

    # ================================================================
    # 用户打断（Steer）— 参考 Claude Code steering 队列
    # ================================================================

    def register_steer_listener(self, task_id: str) -> None:
        """注册打断监听（工具循环开始时调用）"""
        self._steer_signals[task_id] = asyncio.Event()

    def check_steer(self, task_id: str) -> str | None:
        """非阻塞检查是否有打断信号（每个工具执行完后调用）

        Returns:
            打断消息文本，无打断时返回 None
        """
        event = self._steer_signals.get(task_id)
        if event and event.is_set():
            msg = self._steer_messages.pop(task_id, None)
            self._steer_signals.pop(task_id, None)
            return msg
        return None

    def resolve_steer(self, task_id: str, message: str) -> bool:
        """前端打断消息到达时调用，唤醒等待方

        Returns:
            True = 找到并唤醒了监听方，False = 无匹配
        """
        self._steer_messages[task_id] = message
        event = self._steer_signals.get(task_id)
        if event:
            event.set()
            return True
        logger.warning(f"Steer resolve miss | task_id={task_id}")
        return False

    def unregister_steer_listener(self, task_id: str) -> None:
        """清理打断监听（工具循环结束时调用）"""
        self._steer_signals.pop(task_id, None)
        self._steer_messages.pop(task_id, None)

    # ================================================================
    # 用户取消（Cancel）— 转发到 CancelManager（services/cancel_gate.py）
    # ================================================================

    def register_cancel_listener(self, task_id: str) -> None:
        self._cancel.register_listener(task_id)

    def is_cancelled(self, task_id: str) -> bool:
        return self._cancel.is_signalled(task_id)

    def cancel_task(self, task_id: str, org_id: str | None = None) -> bool:
        return self._cancel.cancel(task_id, org_id)

    def unregister_cancel_listener(self, task_id: str) -> None:
        self._cancel.unregister_listener(task_id)

    async def mark_cancelled_gate(
        self, task_id: str, org_id: str | None = None,
    ) -> None:
        await self._cancel.mark_gate(task_id, org_id)

    async def clear_cancelled_gate(
        self, task_id: str, org_id: str | None = None,
    ) -> None:
        await self._cancel.clear_gate(task_id, org_id)

    async def publish_cancelled_gate(
        self,
        task_id: str,
        org_id: str | None = None,
        *,
        action: str,
    ) -> None:
        """把已由 PostgreSQL 控制命令确定的投影闸门同步给其他 Web Worker。"""
        if action not in {"set", "clear"}:
            raise ValueError("unsupported cancelled gate action")
        await self._publish(
            "cancelled_gate", task_id, {"action": action}, org_id=org_id,
        )

    def is_in_cancelled_gate(
        self, task_id: str, org_id: str | None = None,
    ) -> bool:
        return self._cancel.is_in_gate(task_id, org_id)

    async def cleanup_cancelled_gates(self) -> int:
        return await self._cancel.cleanup_gates()

    # ================================================================
    # 心跳与清理
    # ================================================================

    async def update_heartbeat(self, conn_id: str):
        """更新心跳时间"""
        connection = self._conn_index.get(conn_id)
        if connection:
            connection.last_heartbeat = time.time()

    async def cleanup_stale_connections(self):
        """清理超时连接"""
        now = time.time()
        stale_connections = [
            conn_id
            for conn_id, conn in self._conn_index.items()
            if now - conn.last_heartbeat > HEARTBEAT_TIMEOUT
        ]

        for conn_id in stale_connections:
            logger.warning(f"Cleaning stale connection | conn={conn_id}")
            await self.disconnect(conn_id)

    def get_connection_count(self) -> int:
        """获取当前连接数"""
        return len(self._conn_index)

    def get_user_connection_count(self, user_id: str) -> int:
        """获取用户连接数"""
        return len(self._connections.get(user_id, {}))

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            "total_connections": len(self._conn_index),
            "total_users": len(self._connections),
            "total_subscriptions": sum(
                len(s) for s in self._task_subscribers.values()
            ),
            "worker_id": self._worker_id,
            "redis_available": self._redis_available,
        }


# 全局单例
ws_manager = WebSocketManager()
