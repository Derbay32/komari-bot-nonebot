"""Neutral recent-context Redis operations and message schema.

The store consumes a supplied ``redis.asyncio.Redis`` client.  It never creates,
initializes, or closes that client; the komari_context plugin owns the client's
lifecycle.  The single append path atomically pushes and trims the group buffer
to a single bounded capacity, so the only live read path never depends on a
removed background drainer.

ADR-0026 / TSK-229 retired the reply fulfillment workflow: the once-only
assistant-history append and its persistent dedupe evidence keys are gone, so
nothing in this module reserves or cleans up fulfillment identity any more.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .redis_keys import RedisKeys

if TYPE_CHECKING:
    import redis.asyncio as aioredis

#: Maximum number of newest messages retained per group.
#:
#: The current read path requests at most ``context_messages_limit`` (maximum
#: 50); the store keeps headroom without a second retention policy.
RECENT_CONTEXT_BUFFER_CAPACITY = 100

_RECENT_CONTEXT_PUSH_SCRIPT = """
-- recent_context_push_v2
local buffer_key = KEYS[1]
local payload = ARGV[1]
local capacity = tonumber(ARGV[2])

redis.call("RPUSH", buffer_key, payload)
redis.call("LTRIM", buffer_key, -capacity, -1)
return 1
"""


@dataclass(frozen=True)
class MessageSchema:
    """消息数据结构。"""

    user_id: str
    user_nickname: str
    group_id: str
    content: str
    timestamp: float
    message_id: str
    is_bot: bool = False


class RecentContextStore:
    """Shared recent-context operations over an externally owned Redis client."""

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    @property
    def redis(self) -> aioredis.Redis:
        """Return the supplied Redis client; ownership stays with the caller."""
        return self._redis

    async def push_message(
        self,
        group_id: str,
        message: MessageSchema,
    ) -> None:
        """原子追加消息并按共享容量保留最新记录。"""
        key = RedisKeys.buffer(group_id)
        data = {
            "user_id": message.user_id,
            "user_nickname": message.user_nickname,
            "group_id": message.group_id,
            "content": message.content,
            "timestamp": message.timestamp,
            "message_id": message.message_id,
            "is_bot": message.is_bot,
        }
        await self.redis.execute_command(
            "EVAL",
            _RECENT_CONTEXT_PUSH_SCRIPT,
            1,
            key,
            json.dumps(data, ensure_ascii=False),
            RECENT_CONTEXT_BUFFER_CAPACITY,
        )

    async def get_buffer(
        self,
        group_id: str,
        limit: int = RECENT_CONTEXT_BUFFER_CAPACITY,
    ) -> list[MessageSchema]:
        """读取缓冲区最新消息；读取路径不写入也不裁剪。"""
        if limit <= 0:
            return []

        key = RedisKeys.buffer(group_id)
        # 读取尾部最近 N 条消息，Redis 会保持原有顺序返回。
        raw_data = await self.redis.lrange(key, -limit, -1)  # type: ignore[arg-type]

        return [self._deserialize_message(item) for item in raw_data]

    @staticmethod
    def _deserialize_message(raw_item: str) -> MessageSchema:
        """将 Redis 中的 JSON 文本解析为消息对象。"""
        data = json.loads(raw_item)
        return MessageSchema(
            user_id=data["user_id"],
            user_nickname=data.get("user_nickname") or data["user_id"],
            group_id=data["group_id"],
            content=data["content"],
            timestamp=data["timestamp"],
            message_id=data["message_id"],
            is_bot=data.get("is_bot", False),
        )


__all__ = ["RECENT_CONTEXT_BUFFER_CAPACITY", "MessageSchema", "RecentContextStore"]
