"""TSK-223 记忆对话片段 Redis 有界缓冲（独立键空间 + 原子 Lua 原语）。

键空间独立于近期上下文（``komari_memory:*`` 字节级不变），统一落在
``komari_chat:memory_segment:*`` 下；Redis 客户端由 ``komari_context`` 持有，
本 module 只借用其协议能力（``execute_command``），不新建连接。

每个群维护：活跃发言列表、活跃去重集合（按规范事件身份与追加时刻打分的
ZSET，成员随保留期原子裁剪）、活跃窗口元信息（首末时间/条数/渲染字节数）、
已封口待提交 FIFO 队列、以及两个全局索引集合。

窗口计时（``first_ts`` / ``last_ts``）与发言事件时间严格分离：计时基准取调用方
传入的当前时刻，发言自身的 ``timestamp`` 只留在条目载荷里用于渲染排序与请求
锚点。同一条迟到的角色回复补写因此既不会让活跃窗口提前静默封口，也不会让
新窗口立即超过最长驻留。

全部状态迁移由单一原子 Lua 脚本（``_SEGMENT_SCRIPT``，行首标记
``-- komari_memory_segment`` 是测试替身的分发约定）多路复用完成：追加防重、
条件/强制封口、单群队列 FIFO 裁剪、队头读取、按段身份 CAS 弹出与失败退避
重排、受限清空。切分与容量阈值是 ADR-0025 的内置常量，不新增任何动态配置。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol, cast

from .conversation_render import ConversationEntry, entry_line_bytes

if TYPE_CHECKING:
    from collections.abc import Callable

#: 片段键命名空间：与近期上下文（``komari_memory:*``）完全隔离。
SEGMENT_KEY_PREFIX = "komari_chat:memory_segment:"
_ACTIVE_INDEX_KEY = f"{SEGMENT_KEY_PREFIX}index:active"
_SEALED_INDEX_KEY = f"{SEGMENT_KEY_PREFIX}index:sealed"

#: 群内连续无新合格消息超过该秒数即静默封口（ADR-0025 主边界）。
SEGMENT_SILENCE_SECONDS = 300.0
#: 单段发言条数上限。
SEGMENT_MAX_ENTRIES = 25
#: 单段渲染正文 UTF-8 字节上限（16 KiB）。
SEGMENT_MAX_CONTENT_BYTES = 16 * 1024
#: 单段最长驻留时限：距片段首条发言超过该秒数必须封口。
SEGMENT_MAX_RESIDENCE_SECONDS = 1800.0
#: 单群已封口待提交片段队列上限（超限 FIFO 淘汰最旧）。
SEGMENT_SEALED_QUEUE_LIMIT = 8
#: 单片段最长保留时限（含已封口队列与去重证据）。
SEGMENT_RETENTION_SECONDS = 86400
#: 优雅关闭封口刷盘总超时预算。
SEGMENT_SHUTDOWN_TIMEOUT_SECONDS = 5.0

_MSG_PAYLOAD_INVALID = "segment_payload_invalid"

_SEGMENT_SCRIPT = """
-- komari_memory_segment
-- 记忆对话片段有界缓冲的唯一原子原语多路复用器（ADR-0025）。
-- KEYS: 1 活跃列表 2 活跃元信息 3 去重 ZSET 4 活跃群索引 5 已封口队列
--       6 待提交群索引 7 片段序号
-- ARGV: 1 操作 2 群号 3.. 操作参数
local active = KEYS[1]
local meta = KEYS[2]
local seen = KEYS[3]
local active_index = KEYS[4]
local sealed = KEYS[5]
local sealed_index = KEYS[6]
local seq = KEYS[7]
local op = ARGV[1]
local group = ARGV[2]

local function prune_seen(now, retention)
  redis.call("ZREMRANGEBYSCORE", seen, "-inf", "(" .. tostring(now - retention))
  redis.call("EXPIRE", seen, retention)
end

local function seal_window(now, max_sealed, retention)
  local count = tonumber(redis.call("HGET", meta, "count") or "0")
  if count <= 0 then
    redis.call("DEL", active)
    redis.call("DEL", meta)
    redis.call("SREM", active_index, group)
    return 0
  end
  prune_seen(now, retention)
  local entries = redis.call("LRANGE", active, 0, -1)
  local segment_id = group .. ":" .. tostring(redis.call("INCR", seq))
  local payload = '{"segment_id":"' .. segment_id .. '","sealed_at":' .. now
    .. ',"next_attempt_at":' .. now .. ',"attempt_count":0,"entries":['
    .. table.concat(entries, ",") .. "]}"
  redis.call("RPUSH", sealed, payload)
  local overflow = redis.call("LLEN", sealed) - max_sealed
  if overflow > 0 then
    redis.call("LPOP", sealed, overflow)
  end
  redis.call("EXPIRE", sealed, retention)
  redis.call("SADD", sealed_index, group)
  redis.call("DEL", active)
  redis.call("DEL", meta)
  redis.call("SREM", active_index, group)
  return 1
end

if op == "append" then
  local entry = ARGV[3]
  local line_bytes = tonumber(ARGV[4])
  local event_key = ARGV[5]
  local now = tonumber(ARGV[6])
  local max_entries = tonumber(ARGV[7])
  local max_bytes = tonumber(ARGV[8])
  local retention = tonumber(ARGV[9])
  local max_sealed = tonumber(ARGV[10])
  if redis.call("ZSCORE", seen, event_key) then
    return {0, 0, tonumber(redis.call("HGET", meta, "count") or "0")}
  end
  redis.call("ZADD", seen, now, event_key)
  prune_seen(now, retention)
  local count = tonumber(redis.call("HGET", meta, "count") or "0")
  local bytes = tonumber(redis.call("HGET", meta, "bytes") or "0")
  -- 字节上限先封口再收新条：已存在条目的活跃段不得因新条越界。
  local sealed_now = 0
  if count > 0 and (bytes + line_bytes + count) >= max_bytes then
    sealed_now = seal_window(now, max_sealed, retention)
    count = 0
    bytes = 0
  end
  if count == 0 then
    -- 新窗口的计时基准是当前时刻，不是发言自身的事件时间：
    -- 补写一条很旧的延迟回复不会立刻超过最长驻留。
    redis.call("HSET", meta, "first_ts", now, "last_ts", now)
  else
    -- 已有窗口绝不因补写的旧发言令 last_ts 倒退（静默计时只前进）。
    local last_ts = tonumber(redis.call("HGET", meta, "last_ts") or "0")
    if now > last_ts then
      redis.call("HSET", meta, "last_ts", now)
    end
  end
  redis.call("HSET", meta, "count", count + 1, "bytes", bytes + line_bytes)
  redis.call("RPUSH", active, entry)
  redis.call("SADD", active_index, group)
  redis.call("EXPIRE", active, retention)
  redis.call("EXPIRE", meta, retention)
  local new_count = count + 1
  local content_bytes = bytes + line_bytes + new_count - 1
  if new_count >= max_entries or content_bytes >= max_bytes then
    -- 单条极长发言自身达标时独立成段并立即封口，绝不丢弃。
    sealed_now = seal_window(now, max_sealed, retention)
  end
  return {1, sealed_now, new_count}
end

if op == "seal" then
  local now = tonumber(ARGV[3])
  local max_sealed = tonumber(ARGV[4])
  local retention = tonumber(ARGV[5])
  local silence = tonumber(ARGV[6])
  local residence = tonumber(ARGV[7])
  local force = ARGV[8] == "1"
  local count = tonumber(redis.call("HGET", meta, "count") or "0")
  if count <= 0 then
    redis.call("DEL", active)
    redis.call("DEL", meta)
    redis.call("SREM", active_index, group)
    return 0
  end
  if not force then
    local last_ts = tonumber(redis.call("HGET", meta, "last_ts") or "0")
    local first_ts = tonumber(redis.call("HGET", meta, "first_ts") or "0")
    if (now - last_ts) < silence and (now - first_ts) < residence then
      return 0
    end
  end
  return seal_window(now, max_sealed, retention)
end

if op == "head" then
  local payload = redis.call("LINDEX", sealed, 0)
  if not payload then
    redis.call("SREM", sealed_index, group)
    return false
  end
  return payload
end

if op == "pop" then
  local expected = ARGV[3]
  local payload = redis.call("LINDEX", sealed, 0)
  if not payload then
    redis.call("SREM", sealed_index, group)
    return 0
  end
  if payload ~= expected then
    return 0
  end
  redis.call("LPOP", sealed)
  if redis.call("LLEN", sealed) == 0 then
    redis.call("SREM", sealed_index, group)
  end
  return 1
end

if op == "defer" then
  local expected = ARGV[3]
  local payload = redis.call("LINDEX", sealed, 0)
  if not payload then
    redis.call("SREM", sealed_index, group)
    return 0
  end
  if payload ~= expected then
    return 0
  end
  redis.call("LSET", sealed, 0, ARGV[4])
  return 1
end

if op == "purge" then
  redis.call("DEL", active)
  redis.call("DEL", meta)
  redis.call("DEL", seen)
  redis.call("DEL", sealed)
  redis.call("DEL", seq)
  redis.call("SREM", active_index, group)
  redis.call("SREM", sealed_index, group)
  return 1
end

if op == "active" then
  return redis.call("LRANGE", active, 0, -1)
end

if op == "queue_length" then
  return redis.call("LLEN", sealed)
end

if op == "active_groups" then
  return redis.call("SMEMBERS", active_index)
end

if op == "sealed_groups" then
  return redis.call("SMEMBERS", sealed_index)
end

return false
"""


class _RedisEvalClient(Protocol):
    """具备 ``execute_command("EVAL", ...)`` 能力的 Redis 客户端（注入）。"""

    async def execute_command(self, command: str, *args: object) -> object: ...


@dataclass(frozen=True, slots=True)
class AppendOutcome:
    """一次追加的结果：是否新增、是否触发即时封口、当前活跃条数。"""

    appended: bool
    sealed: bool
    entry_count: int


@dataclass(frozen=True, slots=True)
class SealedSegment:
    """已封口待提交的不可变记忆对话片段。

    ``raw`` 是队列里的原始载荷，用作 CAS 身份：只有队头仍是同一条载荷时才
    允许弹出或退避重排，保证群内严格 FIFO；``payload_error`` 非空表示载荷
    损坏（此时 ``entries`` 为空，仍可按 CAS 丢弃）。
    """

    segment_id: str
    sealed_at: float
    next_attempt_at: float
    attempt_count: int
    entries: tuple[ConversationEntry, ...] = ()
    raw: str = field(repr=False, default="")
    payload_error: str | None = None

    def to_payload(self) -> dict[str, object]:
        """Return the deterministic Redis payload of this sealed segment."""
        return {
            "segment_id": self.segment_id,
            "sealed_at": self.sealed_at,
            "next_attempt_at": self.next_attempt_at,
            "attempt_count": self.attempt_count,
            "entries": [entry.to_json() for entry in self.entries],
        }

    def with_retry(
        self, *, attempt_count: int, next_attempt_at: float
    ) -> SealedSegment:
        """Return the same segment with an updated retry schedule and payload."""
        payload = self.to_payload()
        payload["attempt_count"] = attempt_count
        payload["next_attempt_at"] = next_attempt_at
        return replace(
            self,
            attempt_count=attempt_count,
            next_attempt_at=next_attempt_at,
            raw=_dump_payload(payload),
        )


def _dump_payload(payload: dict[str, object]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _dump_entry(entry: ConversationEntry) -> str:
    return _dump_payload(entry.to_json())


def _num(value: float) -> str:
    return format(float(value), ".6f")


def _require_number(payload: dict[str, object], name: str) -> float:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(_MSG_PAYLOAD_INVALID)  # noqa: TRY004
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(_MSG_PAYLOAD_INVALID)
    return number


def _decode_segment(raw: str) -> SealedSegment:
    payload: object = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError(_MSG_PAYLOAD_INVALID)  # noqa: TRY004
    segment_id = payload.get("segment_id")
    if not isinstance(segment_id, str) or not segment_id.strip():
        raise ValueError(_MSG_PAYLOAD_INVALID)
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError(_MSG_PAYLOAD_INVALID)  # noqa: TRY004
    return SealedSegment(
        segment_id=segment_id,
        sealed_at=_require_number(payload, "sealed_at"),
        next_attempt_at=_require_number(payload, "next_attempt_at"),
        attempt_count=int(_require_number(payload, "attempt_count")),
        entries=tuple(ConversationEntry.from_json(item) for item in raw_entries),
        raw=raw,
    )


def _segment_from_raw(raw: str) -> SealedSegment:
    """Parse one queue payload; corrupt payloads stay discardable, never raise."""
    try:
        return _decode_segment(raw)
    except (KeyError, TypeError, ValueError):
        return SealedSegment(
            segment_id="",
            sealed_at=0.0,
            next_attempt_at=0.0,
            attempt_count=0,
            raw=raw,
            payload_error=_MSG_PAYLOAD_INVALID,
        )


def _entry_from_raw(raw: str) -> ConversationEntry | None:
    try:
        return ConversationEntry.from_json(json.loads(raw))
    except ValueError:
        return None


class ConversationSegmentStore:
    """按群有界缓冲记忆对话片段：追加、封口、读取队头与 CAS 队列操作。"""

    def __init__(
        self,
        redis_client: _RedisEvalClient,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis_client
        self._clock = clock

    @staticmethod
    def keys_for(group_id: str) -> tuple[str, str, str, str]:
        """该群四个有界缓冲键：活跃列表 / 元信息 / 去重 ZSET / 已封口队列。"""
        return (
            f"{SEGMENT_KEY_PREFIX}active:{group_id}",
            f"{SEGMENT_KEY_PREFIX}meta:{group_id}",
            f"{SEGMENT_KEY_PREFIX}seen:{group_id}",
            f"{SEGMENT_KEY_PREFIX}sealed:{group_id}",
        )

    @staticmethod
    def _seq_key(group_id: str) -> str:
        return f"{SEGMENT_KEY_PREFIX}seq:{group_id}"

    async def _eval(self, op: str, group_id: str, *args: str) -> object:
        active, meta, seen, sealed = self.keys_for(group_id)
        keys = (
            active,
            meta,
            seen,
            _ACTIVE_INDEX_KEY,
            sealed,
            _SEALED_INDEX_KEY,
            self._seq_key(group_id),
        )
        return await self._redis.execute_command(
            "EVAL",
            _SEGMENT_SCRIPT,
            len(keys),
            *keys,
            op,
            group_id,
            *args,
        )

    async def append(
        self,
        group_id: str,
        entry: ConversationEntry,
        *,
        now: float | None = None,
    ) -> AppendOutcome:
        """幂等追加一条发言；触及条数或字节上限时同事务封口。

        ``now`` 是活跃窗口的计时基准（编排器传入自己的时钟）；缺省回落到
        发言自身的事件时间，仅供没有独立时钟的调用方使用。``entry.timestamp``
        始终只作为发言的事件时间保留在载荷里。
        """
        window_now = entry.timestamp if now is None else float(now)
        result = await self._eval(
            "append",
            group_id,
            _dump_entry(entry),
            str(entry_line_bytes(entry)),
            entry.event_key,
            _num(window_now),
            str(SEGMENT_MAX_ENTRIES),
            str(SEGMENT_MAX_CONTENT_BYTES),
            str(SEGMENT_RETENTION_SECONDS),
            str(SEGMENT_SEALED_QUEUE_LIMIT),
        )
        appended, sealed, count = _as_int_triple(result)
        return AppendOutcome(
            appended=appended == 1, sealed=sealed == 1, entry_count=count
        )

    async def seal_due(
        self,
        group_id: str,
        *,
        now: float | None = None,
        force: bool = False,
    ) -> bool:
        """按静默超时/最长驻留（或强制）把当前活跃窗口封口为片段。

        ``now`` 缺省取本 store 的时钟，保持与窗口计时基准同源。
        """
        window_now = self._clock() if now is None else float(now)
        result = await self._eval(
            "seal",
            group_id,
            _num(window_now),
            str(SEGMENT_SEALED_QUEUE_LIMIT),
            str(SEGMENT_RETENTION_SECONDS),
            _num(SEGMENT_SILENCE_SECONDS),
            _num(SEGMENT_MAX_RESIDENCE_SECONDS),
            "1" if force else "0",
        )
        return _as_int(result) == 1

    async def head(self, group_id: str) -> SealedSegment | None:
        """读取该群已封口队列队头（不弹出）；空队列返回 ``None``。"""
        result = await self._eval("head", group_id)
        if not isinstance(result, str) or not result:
            return None
        return _segment_from_raw(result)

    async def pop_head(self, group_id: str, segment: SealedSegment) -> bool:
        """按段载荷 CAS 弹出队头；队头已变则返回 ``False`` 且不改队列。"""
        result = await self._eval("pop", group_id, segment.raw)
        return _as_int(result) == 1

    async def defer_head(
        self,
        group_id: str,
        segment: SealedSegment,
        *,
        attempt_count: int,
        next_attempt_at: float,
    ) -> bool:
        """原地更新队头退避计划（保持 FIFO）；队头已变则返回 ``False``。"""
        updated = segment.with_retry(
            attempt_count=attempt_count,
            next_attempt_at=next_attempt_at,
        )
        result = await self._eval("defer", group_id, segment.raw, updated.raw)
        return _as_int(result) == 1

    async def purge(self, group_id: str) -> None:
        """受限/终态清空：原子删除该群全部活跃与已封口键并退出两个索引。"""
        await self._eval("purge", group_id)

    async def active_entries(self, group_id: str) -> tuple[ConversationEntry, ...]:
        """读取该群当前活跃窗口条目（只读诊断/测试观察面）。"""
        result = await self._eval("active", group_id)
        if not isinstance(result, list):
            return ()
        entries = (_entry_from_raw(str(item)) for item in result)
        return tuple(entry for entry in entries if entry is not None)

    async def queue_length(self, group_id: str) -> int:
        """该群已封口待提交片段数。"""
        return _as_int(await self._eval("queue_length", group_id))

    async def active_groups(self) -> tuple[str, ...]:
        """存在活跃窗口的群索引快照。"""
        return _as_groups(await self._eval("active_groups", ""))

    async def sealed_groups(self) -> tuple[str, ...]:
        """存在已封口待提交片段的群索引快照。"""
        return _as_groups(await self._eval("sealed_groups", ""))


def _as_int(value: object) -> int:
    return int(cast("int | str | bytes", value))


def _as_int_triple(value: object) -> tuple[int, int, int]:
    if not isinstance(value, list | tuple) or len(value) != 3:
        return (0, 0, 0)
    return (_as_int(value[0]), _as_int(value[1]), _as_int(value[2]))


def _as_groups(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    return tuple(sorted(str(item) for item in value))


__all__ = [
    "SEGMENT_KEY_PREFIX",
    "SEGMENT_MAX_CONTENT_BYTES",
    "SEGMENT_MAX_ENTRIES",
    "SEGMENT_MAX_RESIDENCE_SECONDS",
    "SEGMENT_RETENTION_SECONDS",
    "SEGMENT_SEALED_QUEUE_LIMIT",
    "SEGMENT_SHUTDOWN_TIMEOUT_SECONDS",
    "SEGMENT_SILENCE_SECONDS",
    "AppendOutcome",
    "ConversationSegmentStore",
    "SealedSegment",
]
