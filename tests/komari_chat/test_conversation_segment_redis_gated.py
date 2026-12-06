"""TSK-223：片段 Lua 脚本在真实 Redis 上的等价性验收（服务门控）。

离线用例用「脚本语义级 Redis 替身」验证缓冲区逻辑；本文件在
``KOMARI_TEST_REDIS_URL`` / ``KOMARI_TEST_REDIS_SOCKET`` 门控下用同一批断言
验证脚本本体（多路复用、``LPOP key count``、FIFO 裁剪、CAS 与清空）在真实
Redis 上行为一致，未配置真实连接时整体 skip。
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
import redis.asyncio as aioredis

from komari_bot.plugins.komari_chat.services.conversation_render import (
    ConversationEntry,
    render_segment,
)
from komari_bot.plugins.komari_chat.services.conversation_segment_store import (
    SEGMENT_MAX_CONTENT_BYTES,
    SEGMENT_MAX_ENTRIES,
    SEGMENT_MAX_RESIDENCE_SECONDS,
    SEGMENT_RETENTION_SECONDS,
    SEGMENT_SEALED_QUEUE_LIMIT,
    SEGMENT_SILENCE_SECONDS,
    ConversationSegmentStore,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

REDIS_URL = os.getenv("KOMARI_TEST_REDIS_URL", "")
REDIS_SOCKET = os.getenv("KOMARI_TEST_REDIS_SOCKET", "")
REDIS_CONFIGURED = bool(REDIS_URL or REDIS_SOCKET)

pytestmark = [
    pytest.mark.skipif(
        not REDIS_CONFIGURED,
        reason="未配置真实 Redis 测试连接（KOMARI_TEST_REDIS_URL / KOMARI_TEST_REDIS_SOCKET）",
    ),
    pytest.mark.asyncio,
]

NOW = 1_800_000_000.0


def _client() -> aioredis.Redis:
    if REDIS_URL:
        return aioredis.from_url(REDIS_URL, decode_responses=True)
    return aioredis.Redis(unix_socket_path=REDIS_SOCKET, decode_responses=True)


def _group() -> str:
    return f"tsk223{uuid4().hex[:12]}"


def _entry(index: int, *, body: str = "你好", group: str) -> ConversationEntry:
    return ConversationEntry(
        kind="user",
        event_key=f"user:{group}:{index}",
        speaker="小明",
        body=body,
        timestamp=NOW + index,
        user_id="10001",
        message_id=f"{group}-{index}",
    )


@pytest.fixture
async def client() -> AsyncIterator[aioredis.Redis]:
    redis_client = _client()
    try:
        yield redis_client
    finally:
        await redis_client.aclose()


@pytest.fixture
async def store() -> AsyncIterator[ConversationSegmentStore]:
    client = _client()
    try:
        yield ConversationSegmentStore(client, clock=lambda: NOW)
    finally:
        await client.aclose()


async def test_real_redis_dedupe_count_limit_and_fifo_order(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    first = await segment_store.append(group, _entry(0, group=group))
    duplicate = await segment_store.append(group, _entry(0, group=group))
    assert (first.appended, duplicate.appended) == (True, False)

    for index in range(1, SEGMENT_MAX_ENTRIES):
        await segment_store.append(group, _entry(index, group=group))

    assert await segment_store.queue_length(group) == 1
    head = await segment_store.head(group)
    assert head is not None
    assert len(head.entries) == SEGMENT_MAX_ENTRIES
    assert await segment_store.active_groups() == ()
    assert await segment_store.pop_head(group, head) is True
    assert await segment_store.head(group) is None
    assert await segment_store.sealed_groups() == ()
    await segment_store.purge(group)


async def test_real_redis_byte_limit_pre_split_keeps_content_bounded(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    for index in range(12):
        await segment_store.append(group, _entry(index, body="长" * 900, group=group))

    total = 0
    while (head := await segment_store.head(group)) is not None:
        total += len(head.entries)
        assert len(render_segment(head.entries).encode("utf-8")) < (
            SEGMENT_MAX_CONTENT_BYTES
        )
        assert await segment_store.pop_head(group, head) is True
    total += len(await segment_store.active_entries(group))
    assert total == 12
    await segment_store.purge(group)


async def test_real_redis_silence_and_residence_sealing(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    await segment_store.append(group, _entry(0, group=group))
    await segment_store.append(group, _entry(1, group=group))
    assert (
        await segment_store.seal_due(
            group,
            now=NOW + 1 + SEGMENT_SILENCE_SECONDS - 1,
        )
        is False
    )
    assert (
        await segment_store.seal_due(
            group,
            now=NOW + 1 + SEGMENT_SILENCE_SECONDS + 1,
        )
        is True
    )

    await segment_store.append(group, _entry(2, group=group))
    assert (
        await segment_store.seal_due(
            group,
            now=NOW + SEGMENT_MAX_RESIDENCE_SECONDS + 1,
        )
        is True
    )
    await segment_store.purge(group)


async def test_real_redis_queue_limit_evicts_the_oldest_segment(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    for round_index in range(SEGMENT_SEALED_QUEUE_LIMIT + 2):
        await segment_store.append(
            group,
            ConversationEntry(
                kind="user",
                event_key=f"user:{group}:r{round_index}",
                speaker="小明",
                body=f"第{round_index}轮",
                timestamp=NOW,
                user_id="10001",
                message_id=f"{group}-r{round_index}",
            ),
        )
        await segment_store.seal_due(group, now=NOW, force=True)

    assert await segment_store.queue_length(group) == SEGMENT_SEALED_QUEUE_LIMIT
    head = await segment_store.head(group)
    assert head is not None
    assert "第2轮" in render_segment(head.entries)
    await segment_store.purge(group)


async def test_real_redis_defer_preserves_fifo_head_and_cas_identity(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    await segment_store.append(group, _entry(0, group=group))
    await segment_store.seal_due(group, now=NOW, force=True)
    await segment_store.append(group, _entry(1, group=group))
    await segment_store.seal_due(group, now=NOW, force=True)

    head = await segment_store.head(group)
    assert head is not None
    assert await segment_store.defer_head(
        group,
        head,
        attempt_count=2,
        next_attempt_at=NOW + 120,
    )
    deferred = await segment_store.head(group)
    assert deferred is not None
    assert deferred.segment_id == head.segment_id
    assert deferred.attempt_count == 2
    assert deferred.next_attempt_at == NOW + 120

    assert await segment_store.pop_head(group, head) is False, "CAS 旧载荷不得弹出"
    assert await segment_store.pop_head(group, deferred) is True
    assert await segment_store.head(group) is not None
    await segment_store.purge(group)


async def test_real_redis_purge_clears_every_group_key(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    await segment_store.append(group, _entry(0, group=group))
    await segment_store.seal_due(group, now=NOW, force=True)
    await segment_store.append(group, _entry(1, group=group))

    await segment_store.purge(group)

    assert await segment_store.head(group) is None
    assert await segment_store.active_groups() == ()
    assert await segment_store.sealed_groups() == ()
    assert await segment_store.active_entries(group) == ()


async def test_real_redis_script_is_idempotent_across_replays(
    store: ConversationSegmentStore,
) -> None:
    group = _group()
    segment_store = store

    await segment_store.append(group, _entry(0, group=group))
    await segment_store.append(group, _entry(1, group=group))
    await segment_store.seal_due(group, now=NOW, force=True)
    head = await segment_store.head(group)
    assert head is not None
    duplicate = await segment_store.append(group, _entry(0, group=group))
    assert duplicate.appended is False, "封口后同一规范事件身份仍必须防重"
    assert await segment_store.queue_length(group) == 1
    await segment_store.purge(group)


async def test_real_redis_dedupe_evidence_is_bounded_by_the_retention_window(
    client: aioredis.Redis,
) -> None:
    """去重证据是 ZSET：跨过 24 小时后旧成员被裁剪，不无限增长。"""
    group = _group()
    seen_key = ConversationSegmentStore.keys_for(group)[2]
    clock = [NOW]
    segment_store = ConversationSegmentStore(client, clock=lambda: clock[0])

    await segment_store.append(group, _entry(0, group=group), now=clock[0])
    assert await client.zcard(seen_key) == 1
    assert await client.zscore(seen_key, f"user:{group}:0") == NOW

    clock[0] = NOW + SEGMENT_RETENTION_SECONDS + 5
    await segment_store.append(group, _entry(1, group=group), now=clock[0])

    assert await client.zcard(seen_key) == 1
    assert await client.zscore(seen_key, f"user:{group}:0") is None
    assert await client.zscore(seen_key, f"user:{group}:1") is not None
    await segment_store.purge(group)


async def test_real_redis_dedupe_stays_idempotent_within_the_retention_window(
    client: aioredis.Redis,
) -> None:
    """24 小时内的事件身份即使来自刚裁剪过的 ZSET 仍必须防重。"""
    group = _group()
    clock = [NOW]
    segment_store = ConversationSegmentStore(client, clock=lambda: clock[0])

    await segment_store.append(group, _entry(0, group=group), now=clock[0])
    await segment_store.seal_due(group, now=NOW, force=True)
    clock[0] = NOW + SEGMENT_RETENTION_SECONDS - 5

    duplicate = await segment_store.append(group, _entry(0, group=group), now=clock[0])

    assert duplicate.appended is False
    assert await segment_store.queue_length(group) == 1
    await segment_store.purge(group)


async def test_real_redis_window_clock_ignores_backdated_entries(
    store: ConversationSegmentStore,
) -> None:
    """窗口计时基准取调用方时钟；被回填的早期发言不得让 last_ts 倒退。"""
    group = _group()
    segment_store = store

    await segment_store.append(group, _entry(0, group=group))
    backdated = ConversationEntry(
        kind="role",
        event_key=f"reply:{group}:0",
        speaker="小鞠知花",
        body="晚到的回复",
        timestamp=NOW - 600,
    )
    await segment_store.append(group, backdated, now=NOW + 60)

    assert await segment_store.seal_due(group, now=NOW + 160) is False
    assert await segment_store.seal_due(group, now=NOW + 60 + 301) is True
    await segment_store.purge(group)
