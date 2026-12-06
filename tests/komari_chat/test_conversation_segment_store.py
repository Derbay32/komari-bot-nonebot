"""TSK-223：Redis 有界群对话缓冲（键空间、原子封口、FIFO 与 CAS 队列）。

外部可观察行为测试：只通过 ``ConversationSegmentStore`` 公开操作与
``LuaSemanticRedis``（脚本语义级 Redis 协议替身）观察键内状态，不断言
Lua 转发参数。真实 Redis 上的脚本等价性由
``test_conversation_segment_redis_gated.py`` 门控验收。
"""

from __future__ import annotations

from komari_bot.plugins.komari_chat.services import conversation_segment_store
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
from tests.komari_chat.conversation_segment_support import LuaSemanticRedis

GROUP = "700100"
NOW = 1_800_000_000.0


def _entry(
    index: int,
    *,
    body: str = "你好",
    timestamp: float | None = None,
    event_key: str | None = None,
) -> ConversationEntry:
    return ConversationEntry(
        kind="user",
        event_key=event_key or f"user:{900000 + index}",
        speaker="小明",
        body=body,
        timestamp=NOW + index * 10.0 if timestamp is None else timestamp,
        user_id="10001",
        message_id=str(900000 + index),
    )


def _store() -> tuple[ConversationSegmentStore, LuaSemanticRedis]:
    redis = LuaSemanticRedis()
    return ConversationSegmentStore(redis, clock=lambda: NOW), redis


def test_segment_constants_match_the_adr_0025_builtin_budget() -> None:
    assert SEGMENT_SILENCE_SECONDS == 300
    assert SEGMENT_MAX_ENTRIES == 25
    assert SEGMENT_MAX_CONTENT_BYTES == 16 * 1024
    assert SEGMENT_MAX_RESIDENCE_SECONDS == 1800
    assert SEGMENT_SEALED_QUEUE_LIMIT == 8
    assert SEGMENT_RETENTION_SECONDS == 86400


def test_key_space_is_independent_from_recent_context_keys() -> None:
    store, redis = _store()

    for key in store.keys_for(GROUP):
        assert key.startswith("komari_chat:memory_segment:")
        assert key.endswith(f":{GROUP}")
    assert len(set(store.keys_for(GROUP))) == len(store.keys_for(GROUP))
    assert all(key.startswith("komari_chat:memory_segment:") for key in redis.keys)


async def test_append_is_idempotent_by_canonical_event_identity() -> None:
    store, _redis = _store()
    entry = _entry(1)

    first = await store.append(GROUP, entry)
    duplicate = await store.append(GROUP, entry)

    assert first.appended is True
    assert duplicate.appended is False
    assert duplicate.entry_count == 1
    assert await store.active_groups() == (GROUP,)
    assert await store.sealed_groups() == ()


async def test_entry_count_limit_seals_the_window_at_twenty_five_lines() -> None:
    store, _redis = _store()

    for index in range(SEGMENT_MAX_ENTRIES - 1):
        outcome = await store.append(GROUP, _entry(index))
        assert outcome.sealed is False

    final = await store.append(GROUP, _entry(SEGMENT_MAX_ENTRIES - 1))

    assert final.sealed is True
    assert final.entry_count == SEGMENT_MAX_ENTRIES
    assert await store.active_groups() == ()
    assert await store.sealed_groups() == (GROUP,)
    head = await store.head(GROUP)
    assert head is not None
    assert len(head.entries) == SEGMENT_MAX_ENTRIES


async def test_rendered_byte_limit_seals_and_never_loses_the_triggering_entry() -> None:
    store, _redis = _store()
    # 每条约 2 KiB 中文 UTF-8 正文；8 条越界后应自动封口。
    body = "正" * 700

    sealed_counts: list[int] = []
    for index in range(20):
        outcome = await store.append(GROUP, _entry(index, body=body))
        if outcome.sealed:
            sealed_counts.append(outcome.entry_count)

    assert sealed_counts, "字节上限必须触发封口"
    assert max(sealed_counts) < SEGMENT_MAX_ENTRIES, "是字节上限而非条数上限触发"
    total = 0
    while (head := await store.head(GROUP)) is not None:
        total += len(head.entries)
        assert len(render_segment(head.entries).encode("utf-8")) < (
            SEGMENT_MAX_CONTENT_BYTES
        )
        assert await store.pop_head(GROUP, head) is True
    total += len(await store.active_entries(GROUP))
    assert total == 20


async def test_oversized_single_entry_seals_alone_instead_of_being_dropped() -> None:
    store, _redis = _store()
    huge = _entry(0, body="正" * 6000)

    outcome = await store.append(GROUP, huge)

    assert outcome.appended is True
    assert outcome.sealed is True
    head = await store.head(GROUP)
    assert head is not None
    assert [entry.event_key for entry in head.entries] == [huge.event_key]


async def test_silence_timeout_and_residence_limit_are_both_honoured() -> None:
    store, _redis = _store()
    await store.append(GROUP, _entry(0, timestamp=NOW))
    await store.append(GROUP, _entry(1, timestamp=NOW + 10))

    assert await store.seal_due(GROUP, now=NOW + 10 + SEGMENT_SILENCE_SECONDS - 1) is (
        False
    ), "静默未达 5 分钟不封口"
    assert await store.seal_due(GROUP, now=NOW + 10 + SEGMENT_SILENCE_SECONDS + 1) is (
        True
    ), "连续 5 分钟无新消息即封口"

    await store.append(GROUP, _entry(2, timestamp=NOW))
    await store.append(GROUP, _entry(3, timestamp=NOW + 1750))
    assert await store.seal_due(GROUP, now=NOW + SEGMENT_MAX_RESIDENCE_SECONDS - 1) is (
        False
    ), "距首条不足 30 分钟不因驻留封口"
    assert await store.seal_due(GROUP, now=NOW + SEGMENT_MAX_RESIDENCE_SECONDS + 1) is (
        True
    ), "距片段首条超过 30 分钟必须封口（即使群内仍活跃）"


async def test_force_seal_flushes_the_active_window() -> None:
    store, _redis = _store()
    await store.append(GROUP, _entry(0, timestamp=NOW))

    assert await store.seal_due(GROUP, now=NOW, force=True) is True
    assert await store.sealed_groups() == (GROUP,)
    assert await store.seal_due(GROUP, now=NOW, force=True) is False


async def test_sealed_queue_keeps_the_latest_eight_segments_in_fifo_order() -> None:
    store, _redis = _store()

    for round_index in range(10):
        await store.append(
            GROUP, _entry(0, event_key=f"user:{round_index}", timestamp=NOW)
        )
        await store.seal_due(GROUP, now=NOW, force=True)

    assert await store.queue_length(GROUP) == SEGMENT_SEALED_QUEUE_LIMIT
    head = await store.head(GROUP)
    assert head is not None
    assert head.entries[0].event_key == "user:2", "超限时必须淘汰最旧片段"


async def test_head_and_pop_require_the_same_segment_identity() -> None:
    store, _redis = _store()
    await store.append(GROUP, _entry(0))
    await store.seal_due(GROUP, now=NOW, force=True)
    await store.append(GROUP, _entry(1))
    await store.seal_due(GROUP, now=NOW, force=True)

    head = await store.head(GROUP)
    assert head is not None
    assert await store.pop_head(GROUP, head) is True
    second = await store.head(GROUP)
    assert second is not None
    assert second.segment_id != head.segment_id
    assert await store.pop_head(GROUP, head) is False, "CAS 不匹配不得弹出队头"
    assert await store.pop_head(GROUP, second) is True
    assert await store.head(GROUP) is None
    assert await store.sealed_groups() == ()


async def test_defer_updates_only_the_head_and_preserves_fifo_order() -> None:
    store, _redis = _store()
    await store.append(GROUP, _entry(0))
    await store.seal_due(GROUP, now=NOW, force=True)
    await store.append(GROUP, _entry(1))
    await store.seal_due(GROUP, now=NOW, force=True)

    head = await store.head(GROUP)
    assert head is not None
    assert (
        await store.defer_head(
            GROUP,
            head,
            attempt_count=3,
            next_attempt_at=NOW + 240,
        )
        is True
    )

    deferred = await store.head(GROUP)
    assert deferred is not None
    assert deferred.segment_id == head.segment_id
    assert deferred.attempt_count == 3
    assert deferred.next_attempt_at == NOW + 240
    assert [entry.event_key for entry in deferred.entries] == [
        entry.event_key for entry in head.entries
    ]
    assert await store.pop_head(GROUP, deferred) is True
    assert await store.head(GROUP) is not None


async def test_purge_clears_every_active_and_sealed_key_for_the_group() -> None:
    store, redis = _store()
    await store.append(GROUP, _entry(0))
    await store.seal_due(GROUP, now=NOW, force=True)
    await store.append(GROUP, _entry(1))

    await store.purge(GROUP)

    assert await store.active_groups() == ()
    assert await store.sealed_groups() == ()
    assert await store.head(GROUP) is None
    assert not [key for key in redis.keys if key.endswith(f":{GROUP}")], (
        "清空后不得残留该群键"
    )


async def test_corrupt_sealed_payload_is_reported_not_raised() -> None:
    store, redis = _store()
    await store.append(GROUP, _entry(0))
    await store.seal_due(GROUP, now=NOW, force=True)
    sealed_key = store.keys_for(GROUP)[3]
    redis.lists[sealed_key] = ["{not-json"]

    head = await store.head(GROUP)

    assert head is not None
    assert head.entries == ()
    assert isinstance(head.payload_error, str)
    assert await store.pop_head(GROUP, head) is True


def test_segment_key_prefix_is_the_documented_independent_namespace() -> None:
    assert (
        conversation_segment_store.SEGMENT_KEY_PREFIX == "komari_chat:memory_segment:"
    )
