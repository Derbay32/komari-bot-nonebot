"""判定近期上下文定案规则与作用域协调公开接缝测试（TSK-240）。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest
import redis.asyncio as redis_asyncio
from nonebot import logger

from komari_bot.decision.jev import DecisionMessage, EventIdentity
from komari_bot.plugins.komari_decision.repositories.jev_repository import (
    STATE_BYPASS,
    STATE_CANCELLED,
    STATE_FAILED,
    STATE_FILTERED,
    STATE_QUEUED,
    STATE_RUNNING,
    STATE_SUCCESS,
    RecentSettlementFact,
)
from komari_bot.plugins.komari_decision.services import jev_recent
from komari_bot.plugins.komari_decision.services.jev_recent import (
    DecisionRecentStore,
    ResolveAction,
    scope_keys,
    settle_recent_scope,
    settlement_action_for_fact,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from redis.asyncio import Redis


def _fact(
    state: str,
    reason_code: str = "",
    *,
    recent_retained: bool | None = None,
    handed_off: bool = False,
) -> RecentSettlementFact:
    return RecentSettlementFact(
        state=state,
        reason_code=reason_code,
        recent_retained=recent_retained,
        handed_off=handed_off,
    )


@contextmanager
def _capture_warnings() -> Iterator[list[str]]:
    warnings: list[str] = []

    def _sink(message: Any) -> None:
        warnings.append(str(message))

    handler_id = logger.add(_sink, level="WARNING")
    try:
        yield warnings
    finally:
        logger.remove(handler_id)


def test_dead_resolve_action_for_retention_is_removed() -> None:
    """全仓零调用的死函数 resolve_action_for_retention 不再存在或导出。"""
    assert not hasattr(jev_recent, "resolve_action_for_retention")
    assert "resolve_action_for_retention" not in jev_recent.__all__


@pytest.mark.parametrize(
    ("fact", "expected"),
    [
        # Redis 仅有 provisional、无持久行（如入口事务提交失败）：按确认处理。
        (None, "confirm"),
        # 仍在排队或执行且所有者存活：保持未定案。
        (_fact(STATE_QUEUED), None),
        (_fact(STATE_RUNNING), None),
        # 前置过滤终态：移除。
        (_fact(STATE_FILTERED, "filtered"), "remove"),
        # 撤销与历史停用原因码：即使 recent_retained 为 True 也必须移除。
        (_fact(STATE_CANCELLED, "admission_revoked", recent_retained=True), "remove"),
        (_fact(STATE_CANCELLED, "disabled", recent_retained=True), "remove"),
        # 其余技术失败或中断（无留存布尔值）：保留合格原文。
        (_fact(STATE_FAILED, "provider_error"), "confirm"),
        (_fact(STATE_CANCELLED, "interrupted"), "confirm"),
        (_fact(STATE_BYPASS, "platform_bypass", recent_retained=True), "confirm"),
        # 成功终态严格按持久 recent_retained 布尔值决定。
        (_fact(STATE_SUCCESS, "classified", recent_retained=True), "confirm"),
        (_fact(STATE_SUCCESS, "silent", recent_retained=False), "remove"),
    ],
)
def test_settlement_action_for_fact_covers_all_persistent_states(
    fact: RecentSettlementFact | None,
    expected: ResolveAction | None,
) -> None:
    """持久事实到窗口定案动作的映射覆盖全部分支且不依赖时间推断。"""
    assert settlement_action_for_fact(fact) == expected


def test_settlement_action_for_success_without_recent_retained_fails_closed() -> None:
    """成功行缺失 recent_retained 时失败关闭：返回 None 并记录告警。"""
    with _capture_warnings() as warnings:
        assert settlement_action_for_fact(_fact(STATE_SUCCESS, "silent")) is None

    assert any("成功判定缺少输入缓存处置事实" in record for record in warnings)


class _StubRedis:
    """最小 Redis 边界替身：只暴露 provisional 读取与 settle eval 记录。"""

    def __init__(
        self,
        *,
        provisional: Sequence[str] = (),
        zrange_error: BaseException | None = None,
        eval_error: BaseException | None = None,
    ) -> None:
        self._provisional = tuple(provisional)
        self._zrange_error = zrange_error
        self._eval_error = eval_error
        self.settle_calls: list[dict[str, str]] = []

    async def zrange(self, _key: str, _start: int, _end: int) -> list[bytes]:
        if self._zrange_error is not None:
            raise self._zrange_error
        return [message_id.encode("utf-8") for message_id in self._provisional]

    async def hget(self, _key: str, field: str) -> bytes | None:
        return b"p" if field in self._provisional else None

    async def eval(
        self,
        _script: str,
        numkeys: int,
        *keys_and_args: str,
    ) -> int:
        if self._eval_error is not None:
            raise self._eval_error
        args = keys_and_args[numkeys:]
        pairs = args[1:]
        decisions = {
            pairs[index]: pairs[index + 1] for index in range(0, len(pairs), 2)
        }
        self.settle_calls.append(decisions)
        return len(decisions)


class _StubIngress:
    """轻量 SettlementIngress 替身，记录事务锁内读取与撤权调用。"""

    def __init__(
        self,
        *,
        facts: Mapping[str, RecentSettlementFact] | None = None,
        facts_error: BaseException | None = None,
        revoke_error: BaseException | None = None,
        events: list[str] | None = None,
    ) -> None:
        self._facts = dict(facts or {})
        self._facts_error = facts_error
        self._revoke_error = revoke_error
        self.events = events if events is not None else []
        self.facts_queries: list[tuple[str, str, str, tuple[str, ...]]] = []
        self.revoked_calls: list[tuple[EventIdentity, tuple[str, ...]]] = []

    async def settlement_facts(
        self,
        *,
        protocol: str,
        account_id: str,
        group_id: str,
        message_ids: Sequence[str],
    ) -> dict[str, RecentSettlementFact]:
        self.events.append("settlement_facts")
        self.facts_queries.append((protocol, account_id, group_id, tuple(message_ids)))
        if self._facts_error is not None:
            raise self._facts_error
        return {
            message_id: self._facts[message_id]
            for message_id in message_ids
            if message_id in self._facts
        }

    async def revoke_unhanded_messages(
        self,
        *,
        identity: EventIdentity,
        message_ids: Sequence[str],
    ) -> None:
        self.events.append("revoke_unhanded_messages")
        self.revoked_calls.append((identity, tuple(message_ids)))
        if self._revoke_error is not None:
            raise self._revoke_error


def _identity(*, group_id: str = "100", message_id: str = "m0") -> EventIdentity:
    return EventIdentity(
        protocol="onebot_v11",
        account_id="acct-1",
        group_id=group_id,
        message_id=message_id,
    )


@pytest.mark.asyncio
async def test_settle_recent_scope_noops_when_no_provisional_entries() -> None:
    redis = _StubRedis(provisional=())
    ingress = _StubIngress()
    admission_called = False

    def admission(_identity: EventIdentity) -> bool:
        nonlocal admission_called
        admission_called = True
        return True

    await settle_recent_scope(
        recent=DecisionRecentStore(cast("Redis", redis)),
        ingress=ingress,
        identity=_identity(),
        admission=admission,
    )

    assert ingress.facts_queries == []
    assert admission_called is False
    assert redis.settle_calls == []


@pytest.mark.asyncio
async def test_settle_recent_scope_noops_when_all_provisional_remain_unsettled() -> (
    None
):
    redis = _StubRedis(provisional=("m-running", "m-missing-bool"))
    ingress = _StubIngress(
        facts={
            "m-running": _fact(STATE_RUNNING),
            "m-missing-bool": _fact(STATE_SUCCESS, "silent"),
        }
    )
    admission_called = False

    def admission(_identity: EventIdentity) -> bool:
        nonlocal admission_called
        admission_called = True
        return True

    await settle_recent_scope(
        recent=DecisionRecentStore(cast("Redis", redis)),
        ingress=ingress,
        identity=_identity(),
        admission=admission,
    )

    assert len(ingress.facts_queries) == 1
    assert admission_called is False
    assert redis.settle_calls == []


@pytest.mark.asyncio
async def test_settle_recent_scope_applies_mixed_facts_and_keeps_unsettled() -> None:
    redis = _StubRedis(
        provisional=(
            "m-orphan",
            "m-running",
            "m-kept",
            "m-noise",
            "m-filtered",
            "m-failed",
            "m-missing-bool",
        )
    )
    ingress = _StubIngress(
        facts={
            "m-running": _fact(STATE_RUNNING),
            "m-kept": _fact(STATE_SUCCESS, "classified", recent_retained=True),
            "m-noise": _fact(STATE_SUCCESS, "silent", recent_retained=False),
            "m-filtered": _fact(STATE_FILTERED, "filtered"),
            "m-failed": _fact(STATE_FAILED, "provider_error"),
            "m-missing-bool": _fact(STATE_SUCCESS, "silent"),
        }
    )

    await settle_recent_scope(
        recent=DecisionRecentStore(cast("Redis", redis)),
        ingress=ingress,
        identity=_identity(),
        admission=lambda _identity: True,
    )

    assert ingress.revoked_calls == []
    assert redis.settle_calls == [
        {
            "m-orphan": "confirm",
            "m-kept": "confirm",
            "m-noise": "remove",
            "m-filtered": "remove",
            "m-failed": "confirm",
        }
    ]


@pytest.mark.asyncio
async def test_settle_recent_scope_revocation_marks_sticky_persists_and_removes_all_pending() -> (
    None
):
    events: list[str] = []

    class _TrackingRedis(_StubRedis):
        async def eval(
            self,
            script: str,
            numkeys: int,
            *keys_and_args: str,
        ) -> int:
            events.append("redis_settle")
            return await super().eval(script, numkeys, *keys_and_args)

    redis = _TrackingRedis(provisional=("m-kept", "m-running"))
    ingress = _StubIngress(
        facts={
            "m-kept": _fact(STATE_SUCCESS, "classified", recent_retained=True),
            "m-running": _fact(STATE_RUNNING),
        },
        events=events,
    )
    sticky_calls: list[tuple[EventIdentity, tuple[str, ...]]] = []

    def on_revoked(identity: EventIdentity, message_ids: Sequence[str]) -> None:
        events.append("on_revoked")
        sticky_calls.append((identity, tuple(message_ids)))

    identity = _identity()
    await settle_recent_scope(
        recent=DecisionRecentStore(cast("Redis", redis)),
        ingress=ingress,
        identity=identity,
        admission=lambda _identity: False,
        on_revoked=on_revoked,
    )

    assert events == [
        "settlement_facts",
        "on_revoked",
        "revoke_unhanded_messages",
        "redis_settle",
    ]
    assert sticky_calls == [(identity, ("m-kept", "m-running"))]
    assert ingress.revoked_calls == [(identity, ("m-kept", "m-running"))]
    assert redis.settle_calls == [{"m-kept": "remove", "m-running": "remove"}]


@pytest.mark.asyncio
async def test_settle_recent_scope_propagates_revocation_persistence_error() -> None:
    redis = _StubRedis(provisional=("m-kept",))
    ingress = _StubIngress(
        facts={"m-kept": _fact(STATE_SUCCESS, "classified", recent_retained=True)},
        revoke_error=RuntimeError("db write failed"),
    )

    with pytest.raises(RuntimeError, match="db write failed"):
        await settle_recent_scope(
            recent=DecisionRecentStore(cast("Redis", redis)),
            ingress=ingress,
            identity=_identity(),
            admission=lambda _identity: False,
        )

    assert redis.settle_calls == []


@pytest.mark.asyncio
async def test_settle_recent_scope_warns_and_suppresses_read_or_commit_errors() -> None:
    with _capture_warnings() as warnings:
        # 1. provisional 读取失败：记录告警并返回。
        ingress = _StubIngress()
        await settle_recent_scope(
            recent=DecisionRecentStore(
                cast("Redis", _StubRedis(zrange_error=RuntimeError("redis down")))
            ),
            ingress=ingress,
            identity=_identity(),
            admission=lambda _identity: True,
        )
        assert ingress.facts_queries == []

        # 2. 持久事实读取失败：记录告警并返回，不提交 settle。
        redis_ok = _StubRedis(provisional=("m1",))
        await settle_recent_scope(
            recent=DecisionRecentStore(cast("Redis", redis_ok)),
            ingress=_StubIngress(facts_error=RuntimeError("pg timeout")),
            identity=_identity(),
            admission=lambda _identity: True,
        )
        assert redis_ok.settle_calls == []

        # 3. Redis settle 提交失败：抑制异常，不阻断上层入口。
        await settle_recent_scope(
            recent=DecisionRecentStore(
                cast(
                    "Redis",
                    _StubRedis(
                        provisional=("m1",), eval_error=RuntimeError("eval failed")
                    ),
                )
            ),
            ingress=_StubIngress(facts={}),
            identity=_identity(),
            admission=lambda _identity: True,
        )

    assert any("输入窗口未定案条目读取失败" in record for record in warnings)
    assert any("输入窗口定案事实读取失败" in record for record in warnings)


@pytest.mark.asyncio
async def test_settle_recent_scope_real_redis_window_lifecycle_and_revocation() -> None:
    """真实 Redis Lua 验收：通过公开接缝完成混合定案与准入撤销清窗。"""
    redis_url = os.getenv("KOMARI_TEST_REDIS_URL", "")
    if not redis_url:
        pytest.skip("未设置 KOMARI_TEST_REDIS_URL，跳过真实 Redis 近期窗口定案测试")

    client = redis_asyncio.from_url(redis_url)
    account_id = f"acct-{uuid4().hex[:8]}"
    group_id = f"group-{uuid4().hex[:8]}"
    keys = scope_keys("onebot_v11", account_id, group_id)
    now = datetime.now(UTC)

    def _msg(message_id: str, text: str, offset_seconds: int) -> DecisionMessage:
        return DecisionMessage(
            message_id=message_id,
            group_id=group_id,
            sender_id="user-1",
            text=text,
            timestamp=now + timedelta(seconds=offset_seconds),
        )

    try:
        store = DecisionRecentStore(client)
        entries = (
            ("m-orphan", "无持久行孤儿", 1),
            ("m-running", "仍在执行中", 2),
            ("m-kept", "保留候选正文", 3),
            ("m-noise", "静默噪声正文", 4),
            ("m-filtered", "被过滤命令正文", 5),
            ("m-missing-bool", "缺失留存标志成功行", 6),
        )
        for message_id, text, offset in entries:
            await store.freeze_for_target(
                protocol="onebot_v11",
                account_id=account_id,
                target=_msg(message_id, text, offset),
                cutoff=now + timedelta(seconds=offset),
            )

        scope_identity = EventIdentity(
            protocol="onebot_v11",
            account_id=account_id,
            group_id=group_id,
            message_id="m-trigger",
        )
        ingress = _StubIngress(
            facts={
                "m-running": _fact(STATE_RUNNING),
                "m-kept": _fact(STATE_SUCCESS, "classified", recent_retained=True),
                "m-noise": _fact(STATE_SUCCESS, "silent", recent_retained=False),
                "m-filtered": _fact(STATE_FILTERED, "filtered"),
                "m-missing-bool": _fact(STATE_SUCCESS, "silent"),
            }
        )
        await settle_recent_scope(
            recent=store,
            ingress=ingress,
            identity=scope_identity,
            admission=lambda _identity: True,
        )

        # 未终结与缺失留存标志的成功行继续保持 provisional；噪声与过滤行已移除。
        assert set(
            await store.provisional_ids(
                protocol="onebot_v11", account_id=account_id, group_id=group_id
            )
        ) == {"m-running", "m-missing-bool"}
        window_ids = [
            item.message_id
            for item in await store.window(
                protocol="onebot_v11", account_id=account_id, group_id=group_id
            )
        ]
        assert window_ids == ["m-orphan", "m-running", "m-kept", "m-missing-bool"]

        # 准入撤销时：持久化撤销并把剩余全部 provisional（含仍在执行与缺失标志行）移除，
        # 同时不删除已经 confirmed 的既有消息。
        await store.freeze_for_target(
            protocol="onebot_v11",
            account_id=account_id,
            target=_msg("m-new-done", "待撤销新消息", 7),
            cutoff=now + timedelta(seconds=7),
        )
        revoked_batches: list[tuple[str, ...]] = []
        revoke_ingress = _StubIngress(
            facts={
                "m-running": _fact(STATE_RUNNING),
                "m-missing-bool": _fact(STATE_SUCCESS, "silent"),
                "m-new-done": _fact(STATE_SUCCESS, "classified", recent_retained=True),
            }
        )
        await settle_recent_scope(
            recent=store,
            ingress=revoke_ingress,
            identity=scope_identity,
            admission=lambda _identity: False,
            on_revoked=lambda _identity, ids: revoked_batches.append(tuple(ids)),
        )

        assert revoked_batches == [("m-running", "m-missing-bool", "m-new-done")]
        assert revoke_ingress.revoked_calls == [
            (scope_identity, ("m-running", "m-missing-bool", "m-new-done"))
        ]
        assert (
            await store.provisional_ids(
                protocol="onebot_v11", account_id=account_id, group_id=group_id
            )
            == ()
        )
        assert [
            item.message_id
            for item in await store.window(
                protocol="onebot_v11", account_id=account_id, group_id=group_id
            )
        ] == ["m-orphan", "m-kept"]
    finally:
        await client.delete(*keys.all())
        await client.aclose()
